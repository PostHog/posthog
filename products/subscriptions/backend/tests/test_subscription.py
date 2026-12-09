import json
from collections.abc import Callable
from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
from typing import Optional
from uuid import uuid4

import pytest
import time_machine
from unittest.mock import AsyncMock, MagicMock, patch

from django.core.cache import cache
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from parameterized import parameterized
from rest_framework import status
from temporalio.exceptions import WorkflowAlreadyStartedError

from posthog.constants import SUBSCRIPTION_AI_PROMPT_FEATURE_FLAG_KEY, AvailableFeature
from posthog.event_usage import EventSource
from posthog.integrations import SOURCE_MARKER_CONFIG_KEY
from posthog.models import Team, User
from posthog.models.activity_logging.activity_log import ActivityLog
from posthog.models.integration import Integration
from posthog.models.organization import OrganizationMembership
from posthog.models.personal_api_key import PersonalAPIKey
from posthog.models.utils import generate_random_token_personal, hash_key_value
from posthog.slo.context import slo_operation
from posthog.test.insight_queries import browser_filtered_pageview_query, default_pageview_query

from products.access_control.backend.facade.user_access_control import UserAccessControl
from products.access_control.backend.models.access_control import AccessControl
from products.dashboards.backend.models.dashboard import Dashboard
from products.dashboards.backend.models.dashboard_tile import DashboardTile
from products.data_modeling.backend.facade.models import DataWarehouseSavedQuery
from products.product_analytics.backend.facade.models import Insight
from products.subscriptions.backend.facade.api import (
    AI_REPORT_CHARTS_KEY,
    AI_REPORT_DIAGNOSTICS_KEY,
    AI_REPORT_PROMPT_SNAPSHOT_KEY,
    AI_REPORT_QUERY_FAILURE_TYPE,
    AI_REPORT_QUERY_PLAN_STATUS_KEY,
    AI_REPORT_SNAPSHOT_KEY,
    MAX_INSIGHTS,
    TEAMS_WEBHOOK_URL_ERROR,
    TEAMS_WEBHOOK_URL_MASKED_ERROR,
    take_subscription_ownership,
)
from products.subscriptions.backend.facade.contracts import (
    ProcessSubscriptionWorkflowInputs,
    SubscriptionRequestInvalidError,
    SubscriptionTriggerType,
)
from products.subscriptions.backend.facade.testing import AI_QUERY_PLAN_VERSION
from products.subscriptions.backend.logic.subscription_utils import (
    delivery_export_context,
    subscription_credential_denials,
)
from products.subscriptions.backend.logic.visibility import viewable_deliveries, viewable_subscriptions
from products.subscriptions.backend.models.subscription import (
    SUBSCRIPTION_COUNT_ALLOWED_ON_FREE_TIER,
    AIQueryPlanStatus,
    Subscription,
    SubscriptionDelivery,
)
from products.subscriptions.backend.models.subscription_context import SubscriptionContext
from products.subscriptions.backend.temporal.insight_snapshot import build_insight_delivery_snapshot
from products.subscriptions.backend.tests.subscriptions_test_factory import create_subscription

from ee.api.test.base import APILicensedTest

WAREHOUSE_ACCESS_CONTROL_FLAG = "posthog.hogql.database.database._evaluate_warehouse_access_control_flag"
VALID_TEAMS_WEBHOOK_URL = "https://prod-25.westeurope.logic.azure.com:443/workflows/abc/triggers/manual/paths/invoke"
GALLERY_FILES_WRITE_ERROR = (
    "post_all_insights_in_main_message requires the Slack files:write permission. Reconnect Slack to "
    "grant it, or remove the option from delivery_config to save the subscription now. Each delivery "
    "then posts the first image in the main message and the rest as threaded replies."
)
VALID_AI_QUERY_PLAN = {
    "overall_intent": "Count events",
    "steps": [
        {
            "description": "Count matching events",
            "query_type": "hogql",
            "hogql": "SELECT count() FROM events WHERE {{date_range}}",
        }
    ],
}


class TestSubscriptionTemporal(APILicensedTest):
    subscription: Subscription = None  # type: ignore
    dashboard: Dashboard = None  # type: ignore
    insight: Insight = None  # type: ignore

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()

        cls.dashboard = Dashboard.objects.create(team=cls.team, name="example dashboard", created_by=cls.user)
        cls.insight = Insight.objects.create(
            query=browser_filtered_pageview_query(),
            team=cls.team,
            created_by=cls.user,
        )

    def _create_subscription(self, **kwargs):
        payload = {
            "insight": self.insight.id,
            "target_type": "email",
            "target_value": "test@posthog.com",
            "frequency": "weekly",
            "interval": 1,
            "start_date": "2022-01-01T00:00:00",
            "title": "My Subscription",
            "invite_message": "hey there!",
        }

        payload.update(kwargs)
        return self.client.post(f"/api/projects/{self.team.id}/subscriptions", payload)

    def setUp(self):
        super().setUp()
        self._sync_connect_patcher = patch("products.subscriptions.backend.logic.subscription_writes.sync_connect")
        self.mock_sync = self._sync_connect_patcher.start()
        self.mock_temporal_client = MagicMock()
        self.mock_temporal_client.start_workflow = AsyncMock()
        self.mock_sync.return_value = self.mock_temporal_client
        self.addCleanup(self._sync_connect_patcher.stop)

    @pytest.mark.skip_on_multitenancy
    def test_free_org_can_list_subscriptions_without_license(self):
        self.organization.available_product_features = []
        self.organization.save()
        response = self.client.get(f"/api/projects/{self.team.id}/subscriptions/")
        assert response.status_code == status.HTTP_200_OK

    @parameterized.expand(
        [
            ("daily", ["monday", "tuesday", "wednesday", "thursday", "friday"]),
            ("weekly", ["monday", "wednesday", "friday"]),
        ]
    )
    def test_accepts_multiple_delivery_weekdays(self, frequency: str, byweekday: list[str]) -> None:
        response = self._create_subscription(frequency=frequency, byweekday=byweekday, bysetpos=None)

        assert response.status_code == status.HTTP_201_CREATED
        assert response.json()["byweekday"] == byweekday

    @parameterized.expand(
        [
            ("custom", {"width": 1200, "height": 630}, 201),
            ("automatic_height", {"width": 1200, "height": None}, 201),
            ("too_large", {"width": 4001}, 400),
        ]
    )
    def test_subscription_image_size(self, _name, size, expected_status):
        response = self._create_subscription(delivery_config={"image_size": size})
        assert response.status_code == expected_status
        if expected_status == 201:
            assert response.json()["delivery_config"]["image_size"] == size

    def test_a_scoped_keys_table_denials_are_kept_on_the_subscription(self):
        raw_key = generate_random_token_personal()
        PersonalAPIKey.objects.create(
            label="no-tracing",
            user=self.user,
            secure_value=hash_key_value(raw_key),
            scopes=["subscription:write", "insight:read"],
        )
        payload = {
            "insight": self.insight.id,
            "target_type": "email",
            "target_value": "test@posthog.com",
            "frequency": "weekly",
            "interval": 1,
            "start_date": "2022-01-01T00:00:00",
        }
        response = self.client.post(
            f"/api/projects/{self.team.id}/subscriptions", payload, headers={"authorization": f"Bearer {raw_key}"}
        )
        assert response.status_code == 201, response.content
        subscription = Subscription.objects.get(id=response.json()["id"])
        assert subscription.delivery_config["credential_denied_scopes"] == ["tracing"]
        # Each delivery's assets carry them to the export worker, which runs the queries as the owner.
        assert delivery_export_context(subscription.delivery_config)["credential_denied_scopes"] == ["tracing"]

        # The snapshot the delivery keeps runs each insight query as the owner, under the same denials.
        trace_insight = Insight.objects.create(
            team=self.team,
            query={
                "kind": "DataVisualizationNode",
                "source": {"kind": "HogQLQuery", "query": "select name from posthog.trace_spans"},
            },
        )
        with (
            patch("posthog.hogql.query.sync_execute", return_value=([["GET /api"]], [("name", "String")])),
            subscription_credential_denials(subscription),
        ):
            snapshot = build_insight_delivery_snapshot(
                insight=trace_insight, team=self.team, dashboard=None, tile=None, user=self.user
            )
        assert snapshot["query_results"] is None
        assert snapshot["query_error"]["type"] == "TableAccessDeniedError"

        # A later edit by a broader credential keeps them.
        patched = self.client.patch(
            f"/api/projects/{self.team.id}/subscriptions/{subscription.id}",
            {"delivery_config": {"image_size": {"width": 800}}},
            format="json",
        )
        assert patched.status_code == 200, patched.content
        subscription.refresh_from_db()
        assert subscription.delivery_config["credential_denied_scopes"] == ["tracing"]

    def test_a_client_cannot_set_the_credential_denials_on_a_subscription(self):
        response = self._create_subscription(delivery_config={"credential_denied_scopes": ["made_up"]})
        assert response.status_code == 201, response.content
        stored = Subscription.objects.get(id=response.json()["id"]).delivery_config
        assert "credential_denied_scopes" not in stored

    def test_can_create_new_subscription(self):
        response = self._create_subscription()
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        data = response.json()
        assert data == {
            "id": data["id"],
            "resource_type": "insight",
            "dashboard": None,
            "insight": self.insight.id,
            "insight_short_id": self.insight.short_id,
            # Serializer uses f"{name or derived_name}"; when both are None that is the string "None", not null.
            "resource_name": data["resource_name"],
            "dashboard_export_insights": [],
            "prompt": None,
            "ai_prompt_config": {},
            "contexts": [],
            "ai_query_plan_status": None,
            "target_type": "email",
            "target_value": "test@posthog.com",
            "frequency": "weekly",
            "interval": 1,
            "byweekday": None,
            "bysetpos": None,
            "count": None,
            "start_date": "2022-01-01T00:00:00Z",
            "until_date": None,
            "created_at": data["created_at"],
            "created_by": data["created_by"],
            "deleted": False,
            "enabled": True,
            "title": "My Subscription",
            "next_delivery_date": data["next_delivery_date"],
            "integration_id": None,
            "invite_message": None,
            "delivery_config": {"post_all_insights_in_main_message": False},
            "summary": "sent every week",
            "summary_enabled": False,
            "summary_prompt_guide": "",
        }

        self.mock_temporal_client.start_workflow.assert_called_once()
        wf_args, wf_kwargs = self.mock_temporal_client.start_workflow.call_args
        assert wf_args[0] == "handle-subscription-value-change"
        activity_inputs = wf_args[1]
        assert isinstance(activity_inputs, ProcessSubscriptionWorkflowInputs)
        assert activity_inputs.subscription_id == data["id"]
        assert activity_inputs.invite_message == "hey there!"

    @parameterized.expand(
        [
            ("default_fires", None, True),
            ("explicit_true_fires", True, True),
            ("opt_out_skips", False, False),
        ]
    )
    def test_create_send_test_now_controls_immediate_delivery(self, _name, send_test_now, should_fire):
        kwargs = {} if send_test_now is None else {"send_test_now": send_test_now}
        response = self._create_subscription(**kwargs)
        assert response.status_code == status.HTTP_201_CREATED, response.content
        assert "send_test_now" not in response.json()
        if should_fire:
            self.mock_temporal_client.start_workflow.assert_called_once()
        else:
            self.mock_temporal_client.start_workflow.assert_not_called()
        # Opting out of the first send must not touch the recurring schedule
        assert Subscription.objects.get(id=response.json()["id"]).next_delivery_date is not None

    @parameterized.expand(
        [
            ("opt_in_fires", True, True),
            ("opt_out_skips", False, False),
        ]
    )
    def test_update_honors_explicit_send_test_now(self, _name, send_test_now, should_fire):
        sub_id = self._create_subscription().json()["id"]
        self.mock_temporal_client.start_workflow.reset_mock()

        # target_value would infer a send on its own — explicit send_test_now must override either way
        payload: dict = {"target_value": "other@posthog.com", "send_test_now": send_test_now}
        response = self.client.patch(f"/api/projects/{self.team.id}/subscriptions/{sub_id}", payload)
        assert response.status_code == status.HTTP_200_OK, response.content
        assert "send_test_now" not in response.json()
        if should_fire:
            self.mock_temporal_client.start_workflow.assert_called_once()
        else:
            self.mock_temporal_client.start_workflow.assert_not_called()

    @parameterized.expand(
        [
            ("a delivery is already in flight", "start_workflow"),
            ("the workflow cannot be started", "start_workflow_raises"),
            ("temporal cannot be reached", "connect_raises"),
            ("reporting the failure also fails", "capture_raises"),
        ]
    )
    def test_update_survives_a_confirmation_delivery_it_cannot_start(self, _name, failure):
        sub_id = self._create_subscription().json()["id"]
        self.mock_temporal_client.start_workflow.reset_mock()
        if failure == "capture_raises":
            self.mock_sync.side_effect = RuntimeError("Failed client connect: Connection refused")
            capture_patcher = patch(
                "products.subscriptions.backend.logic.subscription_writes.capture_exception",
                side_effect=RuntimeError("capture down"),
            )
            capture_patcher.start()
            self.addCleanup(capture_patcher.stop)
        elif failure == "start_workflow":
            self.mock_temporal_client.start_workflow.side_effect = WorkflowAlreadyStartedError(
                f"send-test-now-subscription-{sub_id}", "handle-subscription-value-change"
            )
        elif failure == "start_workflow_raises":
            self.mock_temporal_client.start_workflow.side_effect = RuntimeError("workflow rejected")
        else:
            self.mock_sync.side_effect = RuntimeError("Failed client connect: Connection refused")

        response = self.client.patch(
            f"/api/projects/{self.team.id}/subscriptions/{sub_id}",
            {"send_test_now": True, "title": "Renamed"},
        )

        assert response.status_code == status.HTTP_200_OK, response.content
        assert Subscription.objects.get(id=sub_id).title == "Renamed"

    @parameterized.expand(
        [
            ("the workflow cannot be started", "start_workflow_raises"),
            ("temporal cannot be reached", "connect_raises"),
        ]
    )
    def test_create_survives_a_confirmation_delivery_it_cannot_start(self, _name, failure):
        if failure == "start_workflow_raises":
            self.mock_temporal_client.start_workflow.side_effect = RuntimeError("workflow rejected")
        else:
            self.mock_sync.side_effect = RuntimeError("Failed client connect: Connection refused")

        response = self._create_subscription(title="Made anyway")

        assert response.status_code == status.HTTP_201_CREATED, response.content
        assert Subscription.objects.get(id=response.json()["id"]).title == "Made anyway"

    def test_update_inferred_deliveries_get_unique_workflow_ids(self):
        # Only explicit send_test_now dedupes: two legitimate consecutive recipient edits must
        # both deliver, each under a fresh workflow ID, instead of the second silently deduping.
        sub_id = self._create_subscription().json()["id"]
        self.mock_temporal_client.start_workflow.reset_mock()

        for recipient in ("first@posthog.com", "second@posthog.com"):
            response = self.client.patch(
                f"/api/projects/{self.team.id}/subscriptions/{sub_id}", {"target_value": recipient}
            )
            assert response.status_code == status.HTTP_200_OK, response.content

        assert self.mock_temporal_client.start_workflow.call_count == 2
        workflow_ids = [call.kwargs["id"] for call in self.mock_temporal_client.start_workflow.call_args_list]
        assert all(wf_id.startswith(f"handle-subscription-value-change-{sub_id}-") for wf_id in workflow_ids)
        assert len(set(workflow_ids)) == 2

    @patch("posthog.rate_limit.SubscriptionTestDeliveryThrottle.rate", new="2/minute")
    @patch("posthog.rate_limit.is_rate_limit_enabled", return_value=True)
    def test_update_send_test_now_shares_test_delivery_throttle(self, _rate_limit_enabled_mock):
        throttle_key = f"throttle_subscription_test_delivery_team_{self.team.id}"
        cache.delete(throttle_key)
        self.addCleanup(cache.delete, throttle_key)

        sub_id = self._create_subscription().json()["id"]

        for _ in range(2):
            response = self.client.patch(
                f"/api/projects/{self.team.id}/subscriptions/{sub_id}", {"send_test_now": True}
            )
            assert response.status_code == status.HTTP_200_OK, response.content

        throttled = self.client.patch(f"/api/projects/{self.team.id}/subscriptions/{sub_id}", {"send_test_now": True})
        assert throttled.status_code == status.HTTP_429_TOO_MANY_REQUESTS

        # Plain edits without send_test_now must not be throttled
        plain = self.client.patch(f"/api/projects/{self.team.id}/subscriptions/{sub_id}", {"title": "Still editable"})
        assert plain.status_code == status.HTTP_200_OK, plain.content

    def test_cannot_create_subscription_without_insight_or_dashboard(self):
        response = self.client.post(
            f"/api/projects/{self.team.id}/subscriptions",
            {
                "target_type": "email",
                "target_value": "test@posthog.com",
                "frequency": "weekly",
                "interval": 1,
                "start_date": "2022-01-01T00:00:00",
                "title": "No content source",
            },
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        assert "must have an insight, a dashboard, or a prompt" in str(response.json())

    @parameterized.expand(
        [
            ("missing", None),
            ("zero", 0),
            ("negative", -1),
        ]
    )
    def test_cannot_create_subscription_with_invalid_interval(self, _name: str, interval: Optional[int]):
        payload = {
            "insight": self.insight.id,
            "target_type": "email",
            "target_value": "test@posthog.com",
            "frequency": "weekly",
            "start_date": "2022-01-01T00:00:00",
            "title": "Invalid interval",
        }
        if interval is not None:
            payload["interval"] = interval

        response = self.client.post(f"/api/projects/{self.team.id}/subscriptions", payload)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        assert response.json().get("attr") == "interval"

    def test_can_update_subscription_without_resending_relation(self):
        sub_id = self._create_subscription().json()["id"]
        response = self.client.patch(f"/api/projects/{self.team.id}/subscriptions/{sub_id}", {"title": "Updated title"})
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json()["title"], "Updated title")

    def test_can_create_new_subscription_without_invite_message(self):
        response = self._create_subscription(invite_message=None)
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)

        self.mock_temporal_client.start_workflow.assert_called_once()

    def test_can_update_existing_subscription(self):
        response = self._create_subscription(invite_message=None)
        data = response.json()

        self.mock_temporal_client.start_workflow.assert_called_once()
        self.mock_temporal_client.start_workflow.reset_mock()
        response = self.client.patch(
            f"/api/projects/{self.team.id}/subscriptions/{data['id']}",
            {
                "target_value": "test@posthog.com,new_user@posthog.com",
                "invite_message": "hi new user",
                "send_test_now": True,
            },
        )
        updated_data = response.json()
        assert updated_data["target_value"] == "test@posthog.com,new_user@posthog.com"

        self.mock_temporal_client.start_workflow.assert_called_once()
        wf_args, _ = self.mock_temporal_client.start_workflow.call_args
        activity_inputs = wf_args[1]
        assert activity_inputs.previous_target_value == "test@posthog.com"
        assert activity_inputs.previous_value == "test@posthog.com"
        assert activity_inputs.invite_message == "hi new user"

    # Each setup builds a subscription and returns (sub_id, patch_payload) for the parameterized
    # delivery test below. Cases vary only in fixtures and payload; the fire/no-fire assertion is shared.
    # Reusable builders for the inline case factories below. Anything a lambda can't express (multi-row
    # ORM setup, the verbose dashboard POST, tile side effects) lives here; the per-case payload stays inline.
    def _basic_sub(self) -> int:
        return self._create_subscription(invite_message=None).json()["id"]

    def _disabled_email_sub(self) -> int:
        return Subscription.objects.create(
            team=self.team,
            created_by=self.user,
            target_type="email",
            target_value="vasco@posthog.com",
            frequency="daily",
            start_date=timezone.now(),
            insight=self.insight,
            title="t",
            enabled=False,
        ).id

    def _dashboard_sub(self, tile_insights: list[Insight], export_insights: list[Insight]) -> int:
        # Dashboard subscriptions can only export insights that are dashboard tiles, so add a tile per
        # insight before posting. export_insights is the initial selection a case then patches.
        for insight in tile_insights:
            self.dashboard.tiles.create(insight=insight)
        return self.client.post(
            f"/api/projects/{self.team.id}/subscriptions",
            {
                "dashboard": self.dashboard.id,
                "dashboard_export_insights": [insight.id for insight in export_insights],
                "target_type": "email",
                "target_value": "test@posthog.com",
                "frequency": "weekly",
                "interval": 1,
                "start_date": "2022-01-01T00:00:00",
                "title": "Dash",
            },
        ).json()["id"]

    # Each case is (name, build, should_fire); build(test) -> (sub_id, patch_payload). Explicit
    # send_test_now always wins; when omitted, the send is inferred from whether the edit changed
    # what gets delivered (or re-enabled the subscription) — schedule/meta-only edits stay quiet.
    @parameterized.expand(
        [
            ("schedule_only_inferred_no_send", lambda t: (t._basic_sub(), {"frequency": "daily"}), False),
            (
                "schedule_only_with_send",
                lambda t: (t._basic_sub(), {"frequency": "daily", "send_test_now": True}),
                True,
            ),
            (
                "recipient_inferred_send",
                lambda t: (t._basic_sub(), {"target_value": "test@posthog.com,extra@posthog.com"}),
                True,
            ),
            (
                "recipient_with_opt_out",
                lambda t: (
                    t._basic_sub(),
                    {"target_value": "test@posthog.com,extra@posthog.com", "send_test_now": False},
                ),
                False,
            ),
            ("re_enable_inferred_send", lambda t: (t._disabled_email_sub(), {"enabled": True}), True),
            (
                "re_enable_with_opt_out",
                lambda t: (t._disabled_email_sub(), {"enabled": True, "send_test_now": False}),
                False,
            ),
            # send_test_now on an edit that leaves the sub disabled must not deliver.
            ("send_but_left_disabled", lambda t: (t._disabled_email_sub(), {"send_test_now": True}), False),
        ]
    )
    def test_update_fires_delivery_only_when_send_test_now(
        self,
        _name: str,
        build: Callable[["TestSubscriptionTemporal"], tuple[int, dict]],
        should_fire: bool,
    ):
        sub_id, patch_payload = build(self)
        self.mock_temporal_client.start_workflow.reset_mock()

        response = self.client.patch(f"/api/projects/{self.team.id}/subscriptions/{sub_id}", patch_payload)
        assert response.status_code == status.HTTP_200_OK, response.content

        if should_fire:
            self.mock_temporal_client.start_workflow.assert_called_once()
        else:
            self.mock_temporal_client.start_workflow.assert_not_called()

    @time_machine.travel("2026-06-15T10:00:00Z", tick=False)  # Monday — weekly (Sat) is 5 days away, daily is 1 day
    def test_schedule_only_update_still_recomputes_next_delivery_date(self):
        # A schedule edit must not fire a delivery but MUST still reschedule — the model
        # save() recomputes next_delivery_date; this guards that the no-fire short-circuit
        # doesn't accidentally skip the reschedule.
        sub_id = self._create_subscription(invite_message=None, frequency="weekly").json()["id"]
        before = Subscription.objects.get(id=sub_id).next_delivery_date
        self.mock_temporal_client.start_workflow.reset_mock()

        response = self.client.patch(
            f"/api/projects/{self.team.id}/subscriptions/{sub_id}",
            {"frequency": "daily"},
        )
        assert response.status_code == status.HTTP_200_OK, response.content
        self.mock_temporal_client.start_workflow.assert_not_called()
        after = Subscription.objects.get(id=sub_id).next_delivery_date
        # Daily cadence brings the next delivery strictly earlier than the weekly one.
        assert before is not None
        assert after is not None
        assert after < before

    def test_can_create_dashboard_subscription_with_dashboard_export_insights(self):
        self.dashboard.tiles.create(insight=self.insight)
        response = self.client.post(
            f"/api/projects/{self.team.id}/subscriptions",
            {
                "dashboard": self.dashboard.id,
                "dashboard_export_insights": [self.insight.id],
                "target_type": "email",
                "target_value": "test@posthog.com",
                "frequency": "weekly",
                "interval": 1,
                "start_date": "2022-01-01T00:00:00",
                "title": "Dashboard Subscription",
            },
        )
        assert response.status_code == status.HTTP_201_CREATED
        data = response.json()
        assert data["dashboard"] == self.dashboard.id
        assert data["dashboard_export_insights"] == [self.insight.id]

    def test_cannot_create_dashboard_subscription_without_dashboard_export_insights(self):
        response = self.client.post(
            f"/api/projects/{self.team.id}/subscriptions",
            {
                "dashboard": self.dashboard.id,
                "target_type": "email",
                "target_value": "test@posthog.com",
                "frequency": "weekly",
                "interval": 1,
                "start_date": "2022-01-01T00:00:00",
                "title": "Dashboard Subscription",
            },
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json()["attr"] == "dashboard_export_insights"

    def test_can_update_subscription_without_providing_dashboard_export_insights(self):
        self.dashboard.tiles.create(insight=self.insight)
        response = self.client.post(
            f"/api/projects/{self.team.id}/subscriptions",
            {
                "dashboard": self.dashboard.id,
                "dashboard_export_insights": [self.insight.id],
                "target_type": "email",
                "target_value": "test@posthog.com",
                "frequency": "weekly",
                "interval": 1,
                "start_date": "2022-01-01T00:00:00",
                "title": "Dashboard Subscription",
            },
        )
        assert response.status_code == status.HTTP_201_CREATED
        subscription_id = response.json()["id"]

        # Update without providing dashboard_export_insights - should succeed
        response = self.client.patch(
            f"/api/projects/{self.team.id}/subscriptions/{subscription_id}",
            {"title": "Updated Title"},
        )
        assert response.status_code == status.HTTP_200_OK
        assert response.json()["title"] == "Updated Title"
        assert response.json()["dashboard_export_insights"] == [self.insight.id]

    def test_can_update_dashboard_subscription_with_new_insights(self):
        insight_1 = Insight.objects.create(
            query=browser_filtered_pageview_query(),
            team=self.team,
            created_by=self.user,
        )
        insight_2 = Insight.objects.create(
            query=browser_filtered_pageview_query(),
            team=self.team,
            created_by=self.user,
        )
        self.dashboard.tiles.create(insight=insight_1)
        self.dashboard.tiles.create(insight=insight_2)

        response = self.client.post(
            f"/api/projects/{self.team.id}/subscriptions",
            {
                "dashboard": self.dashboard.id,
                "dashboard_export_insights": [insight_1.id],
                "target_type": "email",
                "target_value": "test@posthog.com",
                "frequency": "weekly",
                "interval": 1,
                "start_date": "2022-01-01T00:00:00",
                "title": "Dashboard Subscription",
            },
        )
        assert response.status_code == status.HTTP_201_CREATED
        subscription_id = response.json()["id"]
        assert response.json()["dashboard_export_insights"] == [insight_1.id]

        # Update to include both insights
        response = self.client.patch(
            f"/api/projects/{self.team.id}/subscriptions/{subscription_id}",
            {"dashboard_export_insights": [insight_1.id, insight_2.id]},
        )
        assert response.status_code == status.HTTP_200_OK
        assert sorted(response.json()["dashboard_export_insights"]) == sorted([insight_1.id, insight_2.id])

    def test_cannot_clear_dashboard_export_insights_on_dashboard_subscription(self):
        self.dashboard.tiles.create(insight=self.insight)
        response = self.client.post(
            f"/api/projects/{self.team.id}/subscriptions",
            {
                "dashboard": self.dashboard.id,
                "dashboard_export_insights": [self.insight.id],
                "target_type": "email",
                "target_value": "test@posthog.com",
                "frequency": "weekly",
                "interval": 1,
                "start_date": "2022-01-01T00:00:00",
                "title": "Dashboard Subscription",
            },
        )
        assert response.status_code == status.HTTP_201_CREATED
        subscription_id = response.json()["id"]

        # Try to clear dashboard_export_insights - should fail
        response = self.client.patch(
            f"/api/projects/{self.team.id}/subscriptions/{subscription_id}",
            {"dashboard_export_insights": []},
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json()["attr"] == "dashboard_export_insights"

    def test_dashboard_subscription_enforces_maximum_insights(self):
        insights = []
        for _ in range(MAX_INSIGHTS + 1):
            insight = Insight.objects.create(
                query=browser_filtered_pageview_query(),
                team=self.team,
                created_by=self.user,
            )
            self.dashboard.tiles.create(insight=insight)
            insights.append(insight)

        payload = {
            "dashboard": self.dashboard.id,
            "target_type": "email",
            "target_value": "test@posthog.com",
            "frequency": "weekly",
            "interval": 1,
            "start_date": "2022-01-01T00:00:00",
            "title": "Dashboard Subscription",
        }
        response = self.client.post(
            f"/api/projects/{self.team.id}/subscriptions",
            {**payload, "dashboard_export_insights": [i.id for i in insights[:MAX_INSIGHTS]]},
        )
        assert response.status_code == status.HTTP_201_CREATED

        response = self.client.post(
            f"/api/projects/{self.team.id}/subscriptions",
            {
                **payload,
                "dashboard_export_insights": [i.id for i in insights],  # exceeds limit
            },
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json()["attr"] == "dashboard_export_insights"
        assert f"Cannot select more than {MAX_INSIGHTS} insights" in response.json()["detail"]

    def test_cannot_create_dashboard_subscription_with_insights_from_other_dashboard(self):
        # Create an insight that belongs to a different dashboard
        other_dashboard = Dashboard.objects.create(team=self.team, name="other dashboard", created_by=self.user)
        other_insight = Insight.objects.create(
            query=browser_filtered_pageview_query(),
            team=self.team,
            created_by=self.user,
        )
        other_dashboard.tiles.create(insight=other_insight)

        self.dashboard.tiles.create(insight=self.insight)
        response = self.client.post(
            f"/api/projects/{self.team.id}/subscriptions",
            {
                "dashboard": self.dashboard.id,
                "dashboard_export_insights": [self.insight.id, other_insight.id],
                "target_type": "email",
                "target_value": "test@posthog.com",
                "frequency": "weekly",
                "interval": 1,
                "start_date": "2022-01-01T00:00:00",
                "title": "Dashboard Subscription",
            },
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json()["attr"] == "dashboard_export_insights"
        assert "1 invalid insight(s) selected" in response.json()["detail"]

    def test_cannot_set_dashboard_export_insights_on_insight_subscription(self):
        response = self.client.post(
            f"/api/projects/{self.team.id}/subscriptions",
            {
                "insight": self.insight.id,
                "dashboard_export_insights": [self.insight.id],
                "target_type": "email",
                "target_value": "test@posthog.com",
                "frequency": "weekly",
                "interval": 1,
                "start_date": "2022-01-01T00:00:00",
                "title": "Insight Subscription",
            },
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json()["attr"] == "dashboard_export_insights"
        assert "Cannot set insights selection without a dashboard" in response.json()["detail"]

    def test_cannot_create_dashboard_subscription_with_insights_from_other_team(self):
        # Create another team and insight
        other_team = Team.objects.create(organization=self.organization, name="Other Team")
        other_insight = Insight.objects.create(
            query=browser_filtered_pageview_query(),
            team=other_team,
            created_by=self.user,
        )

        self.dashboard.tiles.create(insight=self.insight)
        response = self.client.post(
            f"/api/projects/{self.team.id}/subscriptions",
            {
                "dashboard": self.dashboard.id,
                "dashboard_export_insights": [other_insight.id],
                "target_type": "email",
                "target_value": "test@posthog.com",
                "frequency": "weekly",
                "interval": 1,
                "start_date": "2022-01-01T00:00:00",
                "title": "Dashboard Subscription",
            },
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json()["attr"] == "dashboard_export_insights"
        assert "not in your team" in response.json()["detail"]

    def test_can_create_slack_subscription_with_valid_integration(self):
        integration = Integration.objects.create(team=self.team, kind="slack", config={})
        response = self._create_subscription(
            target_type="slack",
            target_value="C1234|#general",
            integration_id=integration.id,
        )
        assert response.status_code == status.HTTP_201_CREATED
        assert response.json()["integration_id"] == integration.id

    def test_cannot_create_slack_subscription_without_integration(self):
        response = self._create_subscription(
            target_type="slack",
            target_value="C1234|#general",
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "required for Slack subscriptions" in response.json()["detail"]

    def test_cannot_create_subscription_with_other_teams_integration(self):
        other_team = Team.objects.create(organization=self.organization, name="Other Team")
        other_integration = Integration.objects.create(team=other_team, kind="slack", config={})

        response = self._create_subscription(
            target_type="slack",
            target_value="C1234|#general",
            integration_id=other_integration.id,
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "does not belong to your team" in response.json()["detail"]

    @parameterized.expand(
        [
            ("an insight that does not exist", "insight", "missing", 'Invalid pk "999999" - object does not exist.'),
            ("an insight given as a word", "insight", "word", "Incorrect type. Expected pk value, received str."),
            ("another team's insight", "insight", "other_team", "This insight does not belong to your team."),
            ("another team's dashboard", "dashboard", "other_team", "This dashboard does not belong to your team."),
        ]
    )
    def test_create_rejects_an_unusable_target(self, _name, field, target, detail):
        other_team = Team.objects.create(organization=self.organization, name="Other Team")
        if target == "missing":
            target_id: int | str = 999999
        elif target == "word":
            target_id = "abc"
        elif field == "insight":
            target_id = Insight.objects.create(query=default_pageview_query(), team=other_team, created_by=self.user).id
        else:
            target_id = Dashboard.objects.create(team=other_team, name="Other dashboard").id

        response = self._create_subscription(**{"insight": None, field: target_id})

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json()["attr"] == field
        assert response.json()["detail"] == detail

    def test_can_create_slack_subscription_with_delivery_config(self):
        integration = Integration.objects.create(
            team=self.team, kind="slack", config={"scope": "chat:write,files:write"}
        )
        response = self._create_subscription(
            target_type="slack",
            target_value="C1234|#general",
            integration_id=integration.id,
            delivery_config={"post_all_insights_in_main_message": True},
        )
        assert response.status_code == status.HTTP_201_CREATED
        assert response.json()["delivery_config"] == {"post_all_insights_in_main_message": True}
        subscription = Subscription.objects.get(id=response.json()["id"])
        assert subscription.delivery_config == {"post_all_insights_in_main_message": True}

    def test_cannot_set_post_all_insights_in_main_message_on_email_subscription(self):
        response = self._create_subscription(delivery_config={"post_all_insights_in_main_message": True})
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json()["detail"] == (
            "post_all_insights_in_main_message only applies to Slack subscriptions. "
            "This subscription delivers to email, so remove it from delivery_config."
        )

    def test_can_patch_delivery_config_on_slack_subscription(self):
        integration = Integration.objects.create(
            team=self.team, kind="slack", config={"scope": "chat:write,files:write"}
        )
        subscription_id = self._create_subscription(
            target_type="slack",
            target_value="C1234|#general",
            integration_id=integration.id,
        ).json()["id"]
        response = self.client.patch(
            f"/api/projects/{self.team.id}/subscriptions/{subscription_id}",
            {"delivery_config": {"post_all_insights_in_main_message": True}},
        )
        assert response.status_code == status.HTTP_200_OK
        assert response.json()["delivery_config"] == {"post_all_insights_in_main_message": True}

    def test_patch_replaces_delivery_config_on_non_ai_subscription(self):
        integration = Integration.objects.create(
            team=self.team, kind="slack", config={"scope": "chat:write,files:write"}
        )
        subscription_id = self._create_subscription(
            target_type="slack",
            target_value="C1234|#general",
            integration_id=integration.id,
            delivery_config={"post_all_insights_in_main_message": True},
        ).json()["id"]

        response = self.client.patch(
            f"/api/projects/{self.team.id}/subscriptions/{subscription_id}",
            {"delivery_config": {}},
        )

        assert response.status_code == status.HTTP_200_OK
        assert response.json()["delivery_config"] == {}

    def test_post_all_in_main_requires_files_write_scope(self):
        integration = Integration.objects.create(
            team=self.team, kind="slack", config={"scope": "chat:write,channels:read"}
        )
        res = self.client.post(
            f"/api/projects/{self.team.id}/subscriptions/",
            {
                "target_type": "slack",
                "target_value": "C1|#x",
                "integration_id": integration.id,
                "frequency": "weekly",
                "interval": 1,
                "insight": self.insight.id,
                "start_date": "2026-01-01T00:00:00Z",
                "delivery_config": {"post_all_insights_in_main_message": True},
            },
        )
        assert res.status_code == status.HTTP_400_BAD_REQUEST
        assert res.json()["detail"] == GALLERY_FILES_WRITE_ERROR

    def test_patch_post_all_in_main_requires_files_write_scope(self):
        integration = Integration.objects.create(
            team=self.team, kind="slack", config={"scope": "chat:write,channels:read"}
        )
        subscription_id = self._create_subscription(
            target_type="slack",
            target_value="C1234|#general",
            integration_id=integration.id,
        ).json()["id"]
        res = self.client.patch(
            f"/api/projects/{self.team.id}/subscriptions/{subscription_id}",
            {"delivery_config": {"post_all_insights_in_main_message": True}},
        )
        assert res.status_code == status.HTTP_400_BAD_REQUEST
        # Exact text: an update must not be told to "create" the subscription.
        assert res.json()["detail"] == GALLERY_FILES_WRITE_ERROR

    def test_patch_to_integration_without_files_write_rejects_persisted_gallery_flag(self):
        # Effective-config validation: moving an existing post_all_insights_in_main_message sub to an
        # integration lacking files:write must be rejected even when the PATCH omits delivery_config.
        with_scope = Integration.objects.create(
            team=self.team, kind="slack", config={"scope": "chat:write,files:write"}
        )
        without_scope = Integration.objects.create(
            team=self.team, kind="slack", config={"scope": "chat:write,channels:read"}
        )
        subscription_id = self._create_subscription(
            target_type="slack",
            target_value="C1234|#general",
            integration_id=with_scope.id,
            delivery_config={"post_all_insights_in_main_message": True},
        ).json()["id"]
        res = self.client.patch(
            f"/api/projects/{self.team.id}/subscriptions/{subscription_id}",
            {"integration_id": without_scope.id},
        )
        assert res.status_code == status.HTTP_400_BAD_REQUEST
        assert res.json()["detail"] == GALLERY_FILES_WRITE_ERROR

    def test_stored_ai_display_option_does_not_block_insight_edits(self):
        subscription = create_subscription(team=self.team, insight=self.insight, created_by=self.user)
        Subscription.objects.filter(id=subscription.id).update(delivery_config={"include_images": False})

        res = self.client.patch(f"/api/projects/{self.team.id}/subscriptions/{subscription.id}", {"enabled": False})

        assert res.status_code == status.HTTP_200_OK, res.json()

    def test_patch_slack_to_email_rejects_persisted_gallery_flag(self):
        # Effective-config validation across target_type: a Slack sub with the gallery flag PATCHed to
        # email without resubmitting delivery_config must be rejected, not silently saved as email+flag.
        integration = Integration.objects.create(
            team=self.team, kind="slack", config={"scope": "chat:write,files:write"}
        )
        subscription_id = self._create_subscription(
            target_type="slack",
            target_value="C1234|#general",
            integration_id=integration.id,
            delivery_config={"post_all_insights_in_main_message": True},
        ).json()["id"]
        res = self.client.patch(
            f"/api/projects/{self.team.id}/subscriptions/{subscription_id}",
            {"target_type": "email", "target_value": "a@b.com"},
        )
        assert res.status_code == status.HTTP_400_BAD_REQUEST
        assert "post_all_insights_in_main_message only applies to Slack subscriptions" in str(res.json())

    def test_post_all_in_main_allowed_with_files_write(self):
        integration = Integration.objects.create(
            team=self.team, kind="slack", config={"scope": "chat:write,files:write"}
        )
        res = self.client.post(
            f"/api/projects/{self.team.id}/subscriptions/",
            {
                "target_type": "slack",
                "target_value": "C1|#x",
                "integration_id": integration.id,
                "frequency": "weekly",
                "interval": 1,
                "insight": self.insight.id,
                "start_date": "2026-01-01T00:00:00Z",
                "delivery_config": {"post_all_insights_in_main_message": True},
            },
        )
        assert res.status_code == status.HTTP_201_CREATED

    @parameterized.expand(
        [
            ("non_slack_kind", "hubspot", {}),
            ("warehouse_source_row", "slack", {SOURCE_MARKER_CONFIG_KEY: "Slack"}),
        ]
    )
    def test_cannot_create_slack_subscription_with_unusable_integration(self, _name, kind, config):
        integration = Integration.objects.create(team=self.team, kind=kind, config=config)

        response = self._create_subscription(
            target_type="slack",
            target_value="C1234|#general",
            integration_id=integration.id,
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "does not exist or does not belong to your team" in response.json()["detail"]

    def test_can_create_teams_subscription_with_a_webhook_url(self):
        response = self._create_subscription(target_type="teams", target_value=VALID_TEAMS_WEBHOOK_URL)
        assert response.status_code == status.HTTP_201_CREATED
        assert response.json()["target_type"] == "teams"

    def test_reading_a_teams_subscription_never_returns_the_webhook_url(self):
        # The URL authorizes a post to the channel on its own, so subscription read access must not
        # be enough to obtain it.
        sub_id = self._create_subscription(target_type="teams", target_value=VALID_TEAMS_WEBHOOK_URL).json()["id"]

        response = self.client.get(f"/api/projects/{self.team.id}/subscriptions/{sub_id}")
        listed = self.client.get(f"/api/projects/{self.team.id}/subscriptions").json()["results"]

        assert response.json()["target_value"] == "prod-25.westeurope.logic.azure.com"
        assert [s["target_value"] for s in listed if s["id"] == sub_id] == ["prod-25.westeurope.logic.azure.com"]
        assert "/workflows/" not in json.dumps(response.json())
        assert Subscription.objects.get(id=sub_id).target_value == VALID_TEAMS_WEBHOOK_URL

    @parameterized.expand([("email", "ben@posthog.com"), ("slack", "C1234|#general")])
    def test_reading_a_non_teams_subscription_returns_its_target_value(self, target_type, target_value):
        extra = {}
        if target_type == "slack":
            extra["integration_id"] = Integration.objects.create(team=self.team, kind="slack", config={}).id
        sub_id = self._create_subscription(target_type=target_type, target_value=target_value, **extra).json()["id"]

        response = self.client.get(f"/api/projects/{self.team.id}/subscriptions/{sub_id}")

        assert response.json()["target_value"] == target_value

    def test_patching_an_unrelated_field_keeps_a_teams_subscription_saveable(self):
        # target_value is absent from the PATCH body, so the webhook check falls back to the stored
        # URL. Validating an empty string instead would make every edit of a Teams subscription 400.
        sub_id = self._create_subscription(target_type="teams", target_value=VALID_TEAMS_WEBHOOK_URL).json()["id"]

        response = self.client.patch(f"/api/projects/{self.team.id}/subscriptions/{sub_id}", {"title": "Renamed"})

        assert response.status_code == status.HTTP_200_OK, response.json()
        assert response.json()["title"] == "Renamed"
        assert Subscription.objects.get(id=sub_id).target_value == VALID_TEAMS_WEBHOOK_URL

    def test_patching_a_teams_subscription_with_the_masked_host_is_rejected(self):
        # A client that echoes what it read would otherwise overwrite the stored URL with a value
        # nothing could deliver to.
        sub_id = self._create_subscription(target_type="teams", target_value=VALID_TEAMS_WEBHOOK_URL).json()["id"]

        response = self.client.patch(
            f"/api/projects/{self.team.id}/subscriptions/{sub_id}",
            {"target_value": "prod-25.westeurope.logic.azure.com"},
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json()["attr"] == "target_value"
        assert response.json()["detail"] == TEAMS_WEBHOOK_URL_MASKED_ERROR
        assert Subscription.objects.get(id=sub_id).target_value == VALID_TEAMS_WEBHOOK_URL

    def test_cannot_change_a_teams_subscription_to_another_target_without_replacing_its_webhook_url(self):
        sub_id = self._create_subscription(target_type="teams", target_value=VALID_TEAMS_WEBHOOK_URL).json()["id"]

        response = self.client.patch(f"/api/projects/{self.team.id}/subscriptions/{sub_id}", {"target_type": "email"})

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert Subscription.objects.get(id=sub_id).target_type == Subscription.SubscriptionTarget.TEAMS
        assert Subscription.objects.get(id=sub_id).target_value == VALID_TEAMS_WEBHOOK_URL

    def test_cannot_create_teams_subscription_with_a_lookalike_url(self):
        response = self._create_subscription(target_type="teams", target_value="https://evilpowerautomate.com/x")

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json()["attr"] == "target_value"
        assert response.json()["detail"] == TEAMS_WEBHOOK_URL_ERROR

    @parameterized.expand(
        [
            ("slack_disable", "slack", "C123|#reports", {"enabled": False}, 200),
            ("slack_delete", "slack", "C123|#reports", {"deleted": True}, 200),
            ("teams_disable", "teams", "https://example.com/expired-webhook", {"enabled": False}, 200),
            ("teams_delete", "teams", "https://example.com/expired-webhook", {"deleted": True}, 200),
            (
                "slack_destination_edit",
                "slack",
                "C123|#reports",
                {"enabled": False, "target_value": "C456|#other"},
                400,
            ),
            (
                "teams_destination_edit",
                "teams",
                "https://example.com/expired-webhook",
                {"enabled": False, "target_value": "https://example.com/another-webhook"},
                400,
            ),
        ]
    )
    def test_turning_off_invalid_destination_only_skips_validation_for_unchanged_destination(
        self, _name: str, target_type: str, target_value: str, payload: dict[str, bool | str], expected_status: int
    ) -> None:
        subscription = Subscription.objects.create(
            team=self.team,
            created_by=self.user,
            insight=self.insight,
            target_type=target_type,
            target_value=target_value,
            frequency="daily",
            start_date=timezone.now(),
        )
        response = self.client.patch(f"/api/projects/{self.team.id}/subscriptions/{subscription.id}", payload)
        assert response.status_code == expected_status, response.json()
        subscription.refresh_from_db()
        if expected_status == status.HTTP_200_OK:
            assert not subscription.enabled or subscription.deleted
        else:
            assert subscription.enabled and not subscription.deleted
        self.mock_temporal_client.start_workflow.assert_not_called()

    def test_patch_enabled_true_rejected_when_slack_integration_missing(self):
        """Re-enabling a disabled Slack subscription whose integration is gone must be
        rejected up front — otherwise the next delivery would auto-disable it again
        and the user would receive a confusing email seconds after hitting "Enable".
        """
        integration = Integration.objects.create(team=self.team, kind="slack", config={})
        create_response = self._create_subscription(
            target_type="slack",
            target_value="C1234|#general",
            integration_id=integration.id,
        )
        assert create_response.status_code == status.HTTP_201_CREATED
        subscription_id = create_response.json()["id"]

        # Auto-disable: clear integration and disable the subscription
        Subscription.objects.filter(pk=subscription_id).update(enabled=False, integration=None)

        response = self.client.patch(
            f"/api/projects/{self.team.id}/subscriptions/{subscription_id}",
            {"enabled": True},
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json()["attr"] == "enabled"
        assert "Reconnect Slack" in response.json()["detail"]

    def test_patch_enabled_true_rejected_for_webhook_subscription(self):
        """Webhook delivery is not supported, so a webhook subscription auto-disables on
        first delivery. Re-enabling without changing target_type would just trigger the
        auto-disable path again — surface the precondition failure up front.
        """
        # Webhook subs can be created (target_type is in the model enum) but are
        # auto-disabled by the activity since `webhook` isn't in SUPPORTED_TARGET_TYPES.
        subscription = Subscription.objects.create(
            team=self.team,
            target_type="webhook",
            target_value="https://example.com/hook",
            frequency="daily",
            start_date=timezone.now(),
            insight=self.insight,
            title="webhook sub",
            enabled=False,
        )

        response = self.client.patch(
            f"/api/projects/{self.team.id}/subscriptions/{subscription.id}/",
            {"enabled": True},
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json()["attr"] == "enabled"
        assert "this delivery channel is not currently supported" in response.json()["detail"]

    def _disabled_subscription_of_a_former_member(self) -> Subscription:
        former_member = User.objects.create_user(email="former-member@example.com", first_name="", password=None)
        return Subscription.objects.create(
            team=self.team,
            target_type="email",
            target_value="reader@example.com",
            frequency="daily",
            start_date=timezone.now(),
            insight=self.insight,
            title="left behind",
            created_by=former_member,
            enabled=False,
        )

    def test_patch_enabled_true_rejected_when_the_owner_left(self):
        subscription = self._disabled_subscription_of_a_former_member()

        response = self.client.patch(
            f"/api/projects/{self.team.id}/subscriptions/{subscription.id}/",
            {"enabled": True},
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json()["attr"] == "enabled"
        # The frontend keys its "take ownership" offer, and the cause it shows, on this code.
        assert response.json()["code"] == "owner_left_organization"
        assert (
            "its creator, former-member@example.com, who is no longer in the organization" in response.json()["detail"]
        )

    def test_take_ownership_rejects_subscription_without_content(self) -> None:
        subscription = self._disabled_subscription_of_a_former_member()
        Subscription.objects.filter(pk=subscription.pk).update(insight=None)

        response = self.client.post(f"/api/projects/{self.team.id}/subscriptions/{subscription.id}/take_ownership/", {})

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
        subscription.refresh_from_db()
        assert subscription.created_by != self.user
        assert subscription.enabled is False

    @parameterized.expand(["recipients", "contexts", "scheduler", "content"])
    def test_take_ownership_preserves_concurrent_changes(self, change: str) -> None:
        subscription = self._disabled_subscription_of_a_former_member()
        previous_owner = subscription.created_by
        changed = False
        next_delivery = timezone.now() + timedelta(days=7)

        def edit_before_lock(execute, sql, params, many, context):
            nonlocal changed
            if not changed and 'FROM "posthog_subscription"' in sql and "FOR UPDATE" in sql:
                changed = True
                if change == "recipients":
                    Subscription.objects.filter(pk=subscription.pk).update(target_value="changed@example.com")
                elif change == "contexts":
                    SubscriptionContext.objects.for_team(self.team.id).create(
                        team=self.team, subscription=subscription, insight=self.insight
                    )
                elif change == "scheduler":
                    Subscription.objects.filter(pk=subscription.pk).update(next_delivery_date=next_delivery)
                else:
                    Subscription.objects.filter(pk=subscription.pk).update(insight=None)
            return execute(sql, params, many, context)

        if change == "scheduler":
            subscription.enabled = True
            subscription.save()
        with (
            self.captureOnCommitCallbacks(execute=True),
            connection.execute_wrapper(edit_before_lock),
            pytest.raises(SubscriptionRequestInvalidError) if change == "content" else nullcontext(),
        ):
            take_subscription_ownership(
                team=self.team,
                organization=self.organization,
                actor=self.user,
                owner=self.user,
                viewer=UserAccessControl(user=self.user, team=self.team),
                subscription_id=subscription.id,
                analytics_props={"source": EventSource.WEB},
            )

            self.mock_temporal_client.start_workflow.assert_not_called()

        assert changed
        subscription.refresh_from_db()
        if change == "content":
            assert subscription.created_by == previous_owner
            assert subscription.enabled is False
            assert not ActivityLog.objects.filter(
                scope="Subscription",
                item_id=str(subscription.id),
                activity__in=["took_ownership", "transferred_ownership"],
            ).exists()
        else:
            assert subscription.created_by == self.user
            assert subscription.enabled is True
            if change == "scheduler":
                assert subscription.next_delivery_date == next_delivery
            elif change == "recipients":
                assert subscription.target_value == "changed@example.com"
            else:
                assert (
                    SubscriptionContext.objects.for_team(self.team.id)
                    .filter(subscription=subscription, insight=self.insight)
                    .exists()
                )
        if change in ("recipients", "contexts"):
            delivery = self.mock_temporal_client.start_workflow.call_args.args[1]
            assert delivery.subscription_id == subscription.id
            assert delivery.previous_target_value == subscription.target_value

    @parameterized.expand(
        [
            (True, OrganizationMembership.Level.MEMBER, False, False),
            (False, OrganizationMembership.Level.MEMBER, False),
            (False, OrganizationMembership.Level.MEMBER, True),
            (True, OrganizationMembership.Level.MEMBER, False),
            (True, OrganizationMembership.Level.MEMBER, True),
            (True, OrganizationMembership.Level.ADMIN, False),
            (True, OrganizationMembership.Level.ADMIN, True),
        ]
    )
    def test_take_ownership_permissions(
        self, another_member: bool, requester_level: int, ai_prompt: bool, member_exists: bool = True
    ) -> None:
        subscription = self._disabled_subscription_of_a_former_member()
        if ai_prompt:
            subscription.insight = None
            subscription.prompt = "Summarize weekly signups"
            subscription.save()
        previous_owner = subscription.created_by
        owner = self.user
        if another_member:
            owner = User.objects.create_user(email="new-owner@example.com", first_name="New owner", password=None)
            if member_exists:
                OrganizationMembership.objects.create(organization=self.organization, user=owner)
        self.organization_membership.level = requester_level
        self.organization_membership.save()

        with patch("products.subscriptions.backend.logic.subscription_writes.posthoganalytics.capture") as capture:
            response = self.client.post(
                f"/api/projects/{self.team.id}/subscriptions/{subscription.id}/take_ownership/",
                {"user_uuid": str(owner.uuid)} if another_member else {},
            )

        subscription.refresh_from_db()
        if another_member and requester_level == OrganizationMembership.Level.MEMBER:
            assert response.status_code == status.HTTP_403_FORBIDDEN, response.content
            assert "organization admin" in response.json()["detail"]
            assert subscription.created_by == previous_owner
            assert subscription.enabled is False
            assert not ActivityLog.objects.filter(
                scope="Subscription",
                item_id=str(subscription.id),
                activity__in=["took_ownership", "transferred_ownership"],
            ).exists()
            return
        assert response.status_code == status.HTTP_200_OK, response.content
        assert subscription.created_by == owner
        assert subscription.enabled is True
        assert response.json()["created_by"]["id"] == owner.id
        delivery_events = [
            call.kwargs
            for call in capture.call_args_list
            if call.kwargs.get("event") == "subscription_update_delivery_intent"
        ]
        assert len(delivery_events) == 1
        assert delivery_events[0]["distinct_id"] == str(self.user.distinct_id)
        # created_by is excluded from the save diff, so the takeover logs its own activity.
        takeover = ActivityLog.objects.get(
            scope="Subscription",
            item_id=str(subscription.id),
            activity="transferred_ownership" if another_member else "took_ownership",
        )
        assert takeover.detail is not None
        assert [change["field"] for change in takeover.detail["changes"]] == ["created_by"]
        assert takeover.user == self.user

    @parameterized.expand(["non_member", "inactive", "no_project_access"])
    def test_transfer_ownership_rejects_ineligible_owner(self, reason: str) -> None:
        subscription = self._disabled_subscription_of_a_former_member()
        previous_owner = subscription.created_by
        owner = User.objects.create_user(
            email="new-owner@example.com", first_name="New owner", password=None, is_active=reason != "inactive"
        )
        if reason != "non_member":
            OrganizationMembership.objects.create(organization=self.organization, user=owner)
        self.organization_membership.level = OrganizationMembership.Level.ADMIN
        self.organization_membership.save()
        if reason == "no_project_access":
            self.organization.available_product_features = [
                {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL}
            ]
            self.organization.save()
            AccessControl.objects.create(
                team=self.team, resource="project", resource_id=str(self.team.id), access_level="none"
            )

        response = self.client.post(
            f"/api/projects/{self.team.id}/subscriptions/{subscription.id}/take_ownership/",
            {"user_uuid": str(owner.uuid)},
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
        subscription.refresh_from_db()
        assert subscription.created_by == previous_owner
        assert subscription.enabled is False

    def test_cannot_create_subscription_with_summary_enabled_without_ai_consent(self):
        self.organization.is_ai_data_processing_approved = False
        self.organization.save()

        response = self._create_subscription(summary_enabled=True)
        assert response.status_code == status.HTTP_403_FORBIDDEN
        assert "AI data processing must be approved" in response.json()["detail"]
        self.mock_temporal_client.start_workflow.assert_not_called()

    def test_can_create_subscription_with_summary_enabled_when_ai_consent_given(self):
        self.organization.is_ai_data_processing_approved = True
        self.organization.save()

        response = self._create_subscription(summary_enabled=True)
        assert response.status_code == status.HTTP_201_CREATED
        assert response.json()["summary_enabled"] is True

    def test_cannot_patch_summary_enabled_true_without_ai_consent(self):
        self.organization.is_ai_data_processing_approved = True
        self.organization.save()
        create_response = self._create_subscription()
        subscription_id = create_response.json()["id"]

        self.organization.is_ai_data_processing_approved = False
        self.organization.save()

        response = self.client.patch(
            f"/api/projects/{self.team.id}/subscriptions/{subscription_id}",
            {"summary_enabled": True},
        )
        assert response.status_code == status.HTTP_403_FORBIDDEN
        assert "AI data processing must be approved" in response.json()["detail"]

    def test_can_patch_unrelated_fields_when_summary_enabled_and_ai_consent_revoked(self):
        self.organization.is_ai_data_processing_approved = True
        self.organization.save()
        create_response = self._create_subscription(summary_enabled=True)
        subscription_id = create_response.json()["id"]

        self.organization.is_ai_data_processing_approved = False
        self.organization.save()

        response = self.client.patch(
            f"/api/projects/{self.team.id}/subscriptions/{subscription_id}",
            {"title": "Updated title"},
        )
        assert response.status_code == status.HTTP_200_OK
        assert response.json()["title"] == "Updated title"

    def test_can_create_subscription_with_prompt_guide(self):
        self.organization.is_ai_data_processing_approved = True
        self.organization.save()

        response = self._create_subscription(summary_enabled=True, summary_prompt_guide="focus on revenue trends")

        assert response.status_code == status.HTTP_201_CREATED
        assert response.json()["summary_prompt_guide"] == "focus on revenue trends"

    @parameterized.expand(
        [
            ("allow_non_empty_patch", {"summary_prompt_guide": "changed"}, status.HTTP_200_OK, "changed"),
            ("allow_clear_via_empty_string", {"summary_prompt_guide": ""}, status.HTTP_200_OK, ""),
            ("allow_unrelated_patch", {"title": "Updated title"}, status.HTTP_200_OK, "original"),
        ]
    )
    def test_prompt_guide_patch_behaviour(
        self, case_name: str, payload: dict, expected_status: int, expected_body_fragment
    ):
        self.organization.is_ai_data_processing_approved = True
        self.organization.save()
        create_response = self._create_subscription(summary_enabled=True, summary_prompt_guide="original")
        subscription_id = create_response.json()["id"]

        response = self.client.patch(
            f"/api/projects/{self.team.id}/subscriptions/{subscription_id}",
            payload,
        )

        assert response.status_code == expected_status, response.content
        assert response.json()["summary_prompt_guide"] == expected_body_fragment

    def _seed_active_summary_subscriptions(self, count: int) -> list[Subscription]:
        # Build raw rows so we can place an org over its tier cap to exercise
        # grandfathering paths without going through the enforced API.
        return [
            Subscription.objects.create(
                team=self.team,
                insight=self.insight,
                target_type="email",
                target_value=f"existing-{i}@posthog.com",
                frequency="weekly",
                interval=1,
                start_date=datetime(2022, 1, 1, tzinfo=UTC),
                title=f"existing {i}",
                created_by=self.user,
                summary_enabled=True,
            )
            for i in range(count)
        ]

    @parameterized.expand(
        [
            ("create_under_limit", 5, 4, status.HTTP_201_CREATED),
            ("create_at_limit", 5, 5, status.HTTP_402_PAYMENT_REQUIRED),
            ("create_over_limit_grandfathered", 5, 7, status.HTTP_402_PAYMENT_REQUIRED),
            ("create_no_limit_configured", None, 1000, status.HTTP_201_CREATED),
        ]
    )
    def test_create_summary_enabled_respects_org_limit(
        self,
        _name: str,
        limit: int | None,
        existing_active: int,
        expected_status: int,
    ) -> None:
        self.organization.is_ai_data_processing_approved = True
        self.organization.save()
        self._seed_active_summary_subscriptions(existing_active)

        with patch("products.subscriptions.backend.logic.summary_quota.get_organization_limit", return_value=limit):
            response = self._create_subscription(summary_enabled=True)

        assert response.status_code == expected_status, response.content
        if expected_status == status.HTTP_402_PAYMENT_REQUIRED:
            assert "active AI summaries" in response.json()["detail"]

    def test_patch_transition_to_summary_enabled_blocked_at_limit(self) -> None:
        self.organization.is_ai_data_processing_approved = True
        self.organization.save()
        self._seed_active_summary_subscriptions(5)
        # The subscription being patched is currently OFF, so flipping it ON
        # would push the org from 5 -> 6.
        create_response = self._create_subscription(summary_enabled=False)
        sub_id = create_response.json()["id"]

        with patch("products.subscriptions.backend.logic.summary_quota.get_organization_limit", return_value=5):
            patch_response = self.client.patch(
                f"/api/projects/{self.team.id}/subscriptions/{sub_id}",
                {"summary_enabled": True},
            )

        assert patch_response.status_code == status.HTTP_402_PAYMENT_REQUIRED
        assert "active AI summaries" in patch_response.json()["detail"]

    def test_patch_unrelated_field_on_already_enabled_summary_when_org_over_limit(self) -> None:
        # Grandfathered org with 7 active when the limit is 5 must still be
        # able to edit other fields on those rows. PATCHes that don't change
        # summary_enabled don't re-trigger the cap check.
        self.organization.is_ai_data_processing_approved = True
        self.organization.save()
        existing = self._seed_active_summary_subscriptions(7)

        with patch("products.subscriptions.backend.logic.summary_quota.get_organization_limit", return_value=5):
            response = self.client.patch(
                f"/api/projects/{self.team.id}/subscriptions/{existing[0].id}",
                {"title": "renamed while over the cap"},
            )

        assert response.status_code == status.HTTP_200_OK
        assert response.json()["title"] == "renamed while over the cap"
        assert response.json()["summary_enabled"] is True

    @parameterized.expand(
        [
            # The credit gate fires only when a summary is being switched on: an over-budget
            # org is blocked when summary_enabled=True but can still create plain subscriptions.
            ("summary_on_over_budget", True, True, status.HTTP_402_PAYMENT_REQUIRED),
            ("summary_on_under_budget", True, False, status.HTTP_201_CREATED),
            ("summary_off_over_budget", False, True, status.HTTP_201_CREATED),
        ]
    )
    def test_create_summary_enabled_respects_ai_credit_budget(
        self,
        _name: str,
        summary_enabled: bool,
        is_limited: bool,
        expected_status: int,
    ) -> None:
        self.organization.is_ai_data_processing_approved = True
        self.organization.save()

        with patch("products.subscriptions.backend.logic.subscription_writes.is_team_limited", return_value=is_limited):
            response = self._create_subscription(summary_enabled=summary_enabled)

        assert response.status_code == expected_status, response.content
        if expected_status == status.HTTP_402_PAYMENT_REQUIRED:
            assert "AI credit usage limit" in response.json()["detail"]

    def test_patch_transition_to_summary_enabled_blocked_when_over_credit_budget(self) -> None:
        self.organization.is_ai_data_processing_approved = True
        self.organization.save()
        create_response = self._create_subscription(summary_enabled=False)
        sub_id = create_response.json()["id"]

        with patch("products.subscriptions.backend.logic.subscription_writes.is_team_limited", return_value=True):
            patch_response = self.client.patch(
                f"/api/projects/{self.team.id}/subscriptions/{sub_id}",
                {"summary_enabled": True},
            )

        assert patch_response.status_code == status.HTTP_402_PAYMENT_REQUIRED
        assert "AI credit usage limit" in patch_response.json()["detail"]

    def test_patch_unrelated_field_on_already_enabled_summary_when_over_credit_budget(self) -> None:
        # Going over budget mid-month must not trap an org out of editing existing
        # summaries — only transitions *into* an active summary are gated.
        self.organization.is_ai_data_processing_approved = True
        self.organization.save()
        existing = self._seed_active_summary_subscriptions(1)

        with patch("products.subscriptions.backend.logic.subscription_writes.is_team_limited", return_value=True):
            response = self.client.patch(
                f"/api/projects/{self.team.id}/subscriptions/{existing[0].id}",
                {"title": "renamed while over budget"},
            )

        assert response.status_code == status.HTTP_200_OK
        assert response.json()["title"] == "renamed while over budget"
        assert response.json()["summary_enabled"] is True

    @parameterized.expand(
        [
            ("under_limit", 3, 10, False),
            ("at_limit", 5, 5, True),
        ]
    )
    def test_summary_quota_endpoint(
        self,
        _name: str,
        active_count: int,
        limit: int,
        expected_at_limit: bool,
    ) -> None:
        cache.clear()
        self.organization.is_ai_data_processing_approved = True
        self.organization.save()
        self._seed_active_summary_subscriptions(active_count)

        with patch("products.subscriptions.backend.logic.summary_quota.get_organization_limit", return_value=limit):
            response = self.client.get(f"/api/projects/{self.team.id}/subscriptions/summary_quota")

        assert response.status_code == status.HTTP_200_OK, response.content
        payload = response.json()
        assert payload["active_count"] == active_count
        assert payload["limit"] == limit
        assert payload["at_limit"] is expected_at_limit

    def test_summary_quota_endpoint_uses_cache_and_invalidates_on_save(self) -> None:
        # Tight integration check: hot path is the cached read; mutating a
        # subscription via the API busts the cache so the next read reflects
        # the new state without waiting for the TTL.
        cache.clear()
        self.organization.is_ai_data_processing_approved = True
        self.organization.save()
        self._seed_active_summary_subscriptions(2)

        with patch("products.subscriptions.backend.logic.summary_quota.get_organization_limit", return_value=10):
            first = self.client.get(f"/api/projects/{self.team.id}/subscriptions/summary_quota")
            assert first.status_code == status.HTTP_200_OK
            assert first.json()["active_count"] == 2

            # New row added directly in DB should NOT be visible — cache hit.
            self._seed_active_summary_subscriptions(1)
            second = self.client.get(f"/api/projects/{self.team.id}/subscriptions/summary_quota")
            assert second.json()["active_count"] == 2

            # Saving via the API path busts the cache.
            self._create_subscription(summary_enabled=True)
            third = self.client.get(f"/api/projects/{self.team.id}/subscriptions/summary_quota")
            # 2 seeded + 1 direct + 1 via API = 4 active.
            assert third.json()["active_count"] == 4

    def test_cap_hit_emits_event_and_dedupes_within_window(self) -> None:
        # Verifies the cap-hit telemetry fires with rich properties on first
        # block and is suppressed on subsequent blocks within the dedupe
        # window so a misbehaving client can't spam the analytics stream.
        cache.clear()
        self.organization.is_ai_data_processing_approved = True
        self.organization.save()
        self._seed_active_summary_subscriptions(5)

        with (
            patch("products.subscriptions.backend.logic.summary_quota.get_organization_limit", return_value=5),
            patch("products.subscriptions.backend.logic.summary_quota.posthoganalytics.capture") as mock_capture,
        ):
            first = self._create_subscription(summary_enabled=True)
            second = self._create_subscription(summary_enabled=True)

        assert first.status_code == status.HTTP_402_PAYMENT_REQUIRED
        assert second.status_code == status.HTTP_402_PAYMENT_REQUIRED
        assert mock_capture.call_count == 1
        captured_kwargs = mock_capture.call_args.kwargs
        assert captured_kwargs["event"] == "subscription_ai_summary_cap_hit"
        properties = captured_kwargs["properties"]
        assert properties["active_count"] == 5
        assert properties["limit"] == 5
        assert properties["organization_id"] == str(self.organization.id)
        assert properties["is_create"] is True

    def test_restoring_deleted_summary_enabled_subscription_re_checks_cap(self) -> None:
        # An attacker (or a curious user) PATCHing `deleted=False` on a
        # soft-deleted summary_enabled=True subscription must re-trigger the
        # cap — otherwise undeleting can grow the active count past the
        # configured limit without ever flipping summary_enabled.
        self.organization.is_ai_data_processing_approved = True
        self.organization.save()
        self._seed_active_summary_subscriptions(5)
        deleted_summary = Subscription.objects.create(
            team=self.team,
            insight=self.insight,
            target_type="email",
            target_value="restore@posthog.com",
            frequency="weekly",
            interval=1,
            start_date=datetime(2022, 1, 1, tzinfo=UTC),
            title="soft-deleted",
            created_by=self.user,
            summary_enabled=True,
            deleted=True,
        )

        with patch("products.subscriptions.backend.logic.summary_quota.get_organization_limit", return_value=5):
            response = self.client.patch(
                f"/api/projects/{self.team.id}/subscriptions/{deleted_summary.id}",
                {"deleted": False},
            )

        assert response.status_code == status.HTTP_402_PAYMENT_REQUIRED
        assert "active AI summaries" in response.json()["detail"]

    def test_grandfathered_toggle_off_succeeds_but_back_on_blocked(self) -> None:
        # Toggling off frees a slot; toggling back on while still at/over the
        # cap is rejected. Together this enforces "you can't grow past the cap".
        self.organization.is_ai_data_processing_approved = True
        self.organization.save()
        existing = self._seed_active_summary_subscriptions(7)

        with patch("products.subscriptions.backend.logic.summary_quota.get_organization_limit", return_value=5):
            off_response = self.client.patch(
                f"/api/projects/{self.team.id}/subscriptions/{existing[0].id}",
                {"summary_enabled": False},
            )
            on_response = self.client.patch(
                f"/api/projects/{self.team.id}/subscriptions/{existing[0].id}",
                {"summary_enabled": True},
            )

        assert off_response.status_code == status.HTTP_200_OK
        assert off_response.json()["summary_enabled"] is False
        assert on_response.status_code == status.HTTP_402_PAYMENT_REQUIRED
        assert "active AI summaries" in on_response.json()["detail"]

    def test_cap_is_enforced_across_teams_in_the_same_organization(self) -> None:
        # Documents intent: the cap is org-scoped, not team-scoped. Subscriptions
        # spread across multiple teams in the same organization all count toward
        # the same bucket — so a fresh team in a maxed-out org can't add a new
        # summary even if that team has none of its own.
        self.organization.is_ai_data_processing_approved = True
        self.organization.save()

        team_two = Team.objects.create(organization=self.organization, name="Team two")
        team_three = Team.objects.create(organization=self.organization, name="Team three")
        team_three_insight = Insight.objects.create(
            query=browser_filtered_pageview_query(),
            team=team_three,
            created_by=self.user,
        )

        def _seed_for_team(team: Team, count: int) -> None:
            for i in range(count):
                Subscription.objects.create(
                    team=team,
                    insight=Insight.objects.create(
                        query=browser_filtered_pageview_query(),
                        team=team,
                        created_by=self.user,
                    ),
                    target_type="email",
                    target_value=f"{team.id}-{i}@posthog.com",
                    frequency="weekly",
                    interval=1,
                    start_date=datetime(2022, 1, 1, tzinfo=UTC),
                    title=f"existing {team.id}/{i}",
                    created_by=self.user,
                    summary_enabled=True,
                )

        _seed_for_team(self.team, 2)
        _seed_for_team(team_two, 2)
        _seed_for_team(team_three, 1)

        with patch("products.subscriptions.backend.logic.summary_quota.get_organization_limit", return_value=5):
            response = self.client.post(
                f"/api/projects/{team_three.id}/subscriptions",
                {
                    "insight": team_three_insight.id,
                    "target_type": "email",
                    "target_value": "team3-new@posthog.com",
                    "frequency": "weekly",
                    "interval": 1,
                    "start_date": "2022-01-01T00:00:00",
                    "title": "team three's sixth across-org summary",
                    "summary_enabled": True,
                },
            )

        assert response.status_code == status.HTTP_402_PAYMENT_REQUIRED
        assert "active AI summaries" in response.json()["detail"]

    def test_deliver_subscription(self):
        mock_client = MagicMock()
        mock_client.start_workflow = AsyncMock()
        self.mock_sync.return_value = mock_client

        response = self._create_subscription(invite_message=None)
        sub_id = response.json()["id"]
        mock_client.start_workflow.reset_mock()

        response = self.client.post(f"/api/projects/{self.team.id}/subscriptions/{sub_id}/test-delivery/")
        assert response.status_code == status.HTTP_202_ACCEPTED

        # start_workflow is called twice: once for the create (target change) and once for test-delivery
        assert mock_client.start_workflow.call_count == 1
        wf_args, wf_kwargs = mock_client.start_workflow.call_args
        assert wf_args[0] == "handle-subscription-value-change"
        activity_inputs = wf_args[1]
        assert isinstance(activity_inputs, ProcessSubscriptionWorkflowInputs)
        assert activity_inputs.subscription_id == sub_id
        assert activity_inputs.previous_target_value is None
        assert activity_inputs.previous_value is None
        assert activity_inputs.trigger_type == SubscriptionTriggerType.MANUAL
        assert wf_kwargs["id"] == f"test-delivery-subscription-{sub_id}"

    def test_deliver_cross_team_returns_404(self):
        mock_client = MagicMock()
        mock_client.start_workflow = AsyncMock()
        self.mock_sync.return_value = mock_client

        response = self._create_subscription(invite_message=None)
        sub_id = response.json()["id"]

        other_team = Team.objects.create(organization=self.organization, name="Other Team")
        response = self.client.post(f"/api/projects/{other_team.id}/subscriptions/{sub_id}/test-delivery/")
        assert response.status_code == status.HTTP_404_NOT_FOUND

    def test_deliver_deleted_subscription_returns_404(self):
        mock_client = MagicMock()
        mock_client.start_workflow = AsyncMock()
        self.mock_sync.return_value = mock_client

        response = self._create_subscription(invite_message=None)
        sub_id = response.json()["id"]
        Subscription.objects.filter(id=sub_id).update(deleted=True)

        response = self.client.post(f"/api/projects/{self.team.id}/subscriptions/{sub_id}/test-delivery/")
        assert response.status_code == status.HTTP_404_NOT_FOUND

    def test_deliver_disabled_subscription_returns_409(self):
        mock_client = MagicMock()
        mock_client.start_workflow = AsyncMock()
        self.mock_sync.return_value = mock_client

        response = self._create_subscription(invite_message=None)
        sub_id = response.json()["id"]
        Subscription.objects.filter(id=sub_id).update(enabled=False)

        response = self.client.post(f"/api/projects/{self.team.id}/subscriptions/{sub_id}/test-delivery/")
        assert response.status_code == status.HTTP_409_CONFLICT
        assert "Re-enable" in response.json()["detail"]

    def test_deliver_temporal_error_returns_500(self):
        mock_client = MagicMock()
        mock_client.start_workflow = AsyncMock(side_effect=[None, RuntimeError("Temporal unavailable")])
        self.mock_sync.return_value = mock_client

        response = self._create_subscription(invite_message=None)
        sub_id = response.json()["id"]

        response = self.client.post(f"/api/projects/{self.team.id}/subscriptions/{sub_id}/test-delivery/")
        assert response.status_code == status.HTTP_500_INTERNAL_SERVER_ERROR
        assert response.json()["detail"] == "Failed to schedule delivery"

    def test_deliver_concurrent_returns_409(self):
        mock_client = MagicMock()
        mock_client.start_workflow = AsyncMock(
            side_effect=[
                None,  # create subscription
                WorkflowAlreadyStartedError(
                    "test-delivery-subscription-1", "handle-subscription-value-change"
                ),  # test-delivery
            ]
        )
        self.mock_sync.return_value = mock_client

        response = self._create_subscription(invite_message=None)
        sub_id = response.json()["id"]

        response = self.client.post(f"/api/projects/{self.team.id}/subscriptions/{sub_id}/test-delivery/")
        assert response.status_code == status.HTTP_409_CONFLICT

    @patch("posthog.rate_limit.SubscriptionTestDeliveryThrottle.rate", new="3/minute")
    @patch("posthog.rate_limit.is_rate_limit_enabled", return_value=True)
    def test_test_delivery_throttled_per_team_across_subscriptions_and_keys(self, _rate_limit_enabled_mock):
        mock_client = MagicMock()
        mock_client.start_workflow = AsyncMock()
        self.mock_sync.return_value = mock_client

        throttle_key = f"throttle_subscription_test_delivery_team_{self.team.id}"
        cache.delete(throttle_key)
        self.addCleanup(cache.delete, throttle_key)

        def fresh_api_key_headers() -> dict[str, str]:
            raw_key = generate_random_token_personal()
            PersonalAPIKey.objects.create(
                label=f"throttle-{uuid4().hex[:8]}",
                user=self.user,
                secure_value=hash_key_value(raw_key),
                scopes=["*"],
            )
            return {"authorization": f"Bearer {raw_key}"}

        pat_a = fresh_api_key_headers()
        pat_b = fresh_api_key_headers()

        sub_a = self._create_subscription(invite_message=None).json()["id"]
        sub_b = self._create_subscription(invite_message=None).json()["id"]
        mock_client.start_workflow.reset_mock()

        for sub_id, headers in [(sub_a, pat_a), (sub_b, pat_b), (sub_a, pat_b)]:
            response = self.client.post(
                f"/api/projects/{self.team.id}/subscriptions/{sub_id}/test-delivery/",
                headers=headers,
            )
            assert response.status_code == status.HTTP_202_ACCEPTED

        for headers in (pat_a, pat_b):
            response = self.client.post(
                f"/api/projects/{self.team.id}/subscriptions/{sub_b}/test-delivery/",
                headers=headers,
            )
            assert response.status_code == status.HTTP_429_TOO_MANY_REQUESTS

        session_response = self.client.post(f"/api/projects/{self.team.id}/subscriptions/{sub_a}/test-delivery/")
        assert session_response.status_code == status.HTTP_429_TOO_MANY_REQUESTS

        assert mock_client.start_workflow.call_count == 3

    def test_list_subscriptions_defaults_to_newest_created_first(self):
        r1 = self._create_subscription(title="Older")
        assert r1.status_code == status.HTTP_201_CREATED
        first_id = r1.json()["id"]

        r2 = self._create_subscription(title="Newer")
        assert r2.status_code == status.HTTP_201_CREATED
        second_id = r2.json()["id"]

        list_res = self.client.get(f"/api/projects/{self.team.id}/subscriptions/")
        assert list_res.status_code == status.HTTP_200_OK
        results = list_res.json()["results"]
        ids = [row["id"] for row in results]
        assert ids.index(second_id) < ids.index(first_id)

    def test_list_subscriptions_order_by_next_delivery_date(self):
        r1 = self._create_subscription(title="Later delivery")
        r2 = self._create_subscription(title="Earlier delivery")
        assert r1.status_code == status.HTTP_201_CREATED
        assert r2.status_code == status.HTTP_201_CREATED
        first_id = r1.json()["id"]
        second_id = r2.json()["id"]

        Subscription.objects.filter(id=first_id).update(next_delivery_date=datetime(2030, 6, 1, tzinfo=UTC))
        Subscription.objects.filter(id=second_id).update(next_delivery_date=datetime(2030, 1, 1, tzinfo=UTC))

        asc_res = self.client.get(f"/api/projects/{self.team.id}/subscriptions/", {"ordering": "next_delivery_date"})
        assert asc_res.status_code == status.HTTP_200_OK
        asc_ids = [row["id"] for row in asc_res.json()["results"]]
        assert asc_ids.index(second_id) < asc_ids.index(first_id)

        desc_res = self.client.get(f"/api/projects/{self.team.id}/subscriptions/", {"ordering": "-next_delivery_date"})
        assert desc_res.status_code == status.HTTP_200_OK
        desc_ids = [row["id"] for row in desc_res.json()["results"]]
        assert desc_ids.index(first_id) < desc_ids.index(second_id)

    @parameterized.expand(
        [
            (None, "DESC"),
            ("created_at", "ASC"),
            ("-created_at", "DESC"),
            ("title", "ASC"),
            ("-title", "DESC"),
            ("next_delivery_date", "ASC"),
            ("-created_by__email", "DESC"),
        ]
    )
    def test_list_subscriptions_break_sort_ties_on_id(self, ordering, expected_direction):
        first = self._create_subscription(title="Tied subscription")
        second = self._create_subscription(title="Tied subscription")
        assert first.status_code == status.HTTP_201_CREATED
        assert second.status_code == status.HTTP_201_CREATED
        first_id = first.json()["id"]
        second_id = second.json()["id"]
        tied_at = datetime(2030, 1, 1, tzinfo=UTC)
        Subscription.objects.filter(id__in=[first_id, second_id]).update(
            created_at=tied_at,
            next_delivery_date=tied_at,
        )

        params = {"limit": 1}
        if ordering:
            params["ordering"] = ordering
        first_page = self.client.get(f"/api/projects/{self.team.id}/subscriptions/", params)
        second_page = self.client.get(f"/api/projects/{self.team.id}/subscriptions/", {**params, "offset": 1})
        assert first_page.status_code == status.HTTP_200_OK
        assert second_page.status_code == status.HTTP_200_OK

        page_ids = [first_page.json()["results"][0]["id"], second_page.json()["results"][0]["id"]]
        expected_ids = [first_id, second_id] if expected_direction == "ASC" else [second_id, first_id]
        assert page_ids == expected_ids

    @parameterized.expand(
        [
            ("title",),
            ("-title",),
            ("created_at",),
            ("-created_at",),
            ("created_by__email",),
            ("-created_by__email",),
        ]
    )
    def test_list_subscriptions_accepts_ordering_param(self, ordering):
        res = self.client.get(f"/api/projects/{self.team.id}/subscriptions/", {"ordering": ordering})
        assert res.status_code == status.HTTP_200_OK

    def test_list_subscriptions_search_filters_by_title(self):
        self._create_subscription(title="UniqueSearchableTitle")
        self._create_subscription(title="OtherThing")

        list_res = self.client.get(f"/api/projects/{self.team.id}/subscriptions/", {"search": "UniqueSearchableTitle"})
        assert list_res.status_code == status.HTTP_200_OK
        results = list_res.json()["results"]
        assert len(results) == 1
        assert results[0]["title"] == "UniqueSearchableTitle"

    def test_list_subscriptions_search_matches_ai_prompt_text(self):
        # An AI report's subject exists only in its prompt, so without this a caller wanting the
        # reports about one thing has to fetch every ai_prompt row and sift them client-side.
        for title, prompt in [
            ("Tool health", "Report on $mcp_tool_call errors this week."),
            ("Pageviews", "Summarize $pageview trends this week."),
        ]:
            Subscription.objects.create(
                team=self.team,
                created_by=self.user,
                title=title,
                prompt=prompt,
                target_type="email",
                target_value="test@posthog.com",
                frequency="weekly",
                interval=1,
                start_date=datetime(2022, 1, 1, tzinfo=UTC),
            )

        list_res = self.client.get(
            f"/api/projects/{self.team.id}/subscriptions/",
            {"resource_type": "ai_prompt", "search": "$mcp_"},
        )

        assert list_res.status_code == status.HTTP_200_OK
        assert [r["title"] for r in list_res.json()["results"]] == ["Tool health"]

    def test_list_subscriptions_filter_by_resource_type(self):
        self.dashboard.tiles.create(insight=self.insight)
        dash_res = self.client.post(
            f"/api/projects/{self.team.id}/subscriptions",
            {
                "dashboard": self.dashboard.id,
                "dashboard_export_insights": [self.insight.id],
                "target_type": "email",
                "target_value": "test@posthog.com",
                "frequency": "weekly",
                "interval": 1,
                "start_date": "2022-01-01T00:00:00",
                "title": "Dashboard sub",
            },
        )
        assert dash_res.status_code == status.HTTP_201_CREATED
        dash_id = dash_res.json()["id"]

        insight_res = self._create_subscription(title="Insight sub")
        assert insight_res.status_code == status.HTTP_201_CREATED
        insight_id = insight_res.json()["id"]

        only_insight = self.client.get(f"/api/projects/{self.team.id}/subscriptions/", {"resource_type": "insight"})
        assert only_insight.status_code == status.HTTP_200_OK
        ids = {r["id"] for r in only_insight.json()["results"]}
        assert insight_id in ids
        assert dash_id not in ids

        only_dashboard = self.client.get(f"/api/projects/{self.team.id}/subscriptions/", {"resource_type": "dashboard"})
        assert only_dashboard.status_code == status.HTTP_200_OK
        ids_d = {r["id"] for r in only_dashboard.json()["results"]}
        assert dash_id in ids_d
        assert insight_id not in ids_d

    def test_list_subscriptions_filter_by_created_by_uuid(self):
        self._create_subscription(title="Mine")
        other_user = self._create_user("other@posthog.com")

        self.client.force_login(other_user)
        self._create_subscription(title="Theirs")

        self.client.force_login(self.user)
        list_res = self.client.get(f"/api/projects/{self.team.id}/subscriptions/", {"created_by": str(self.user.uuid)})
        assert list_res.status_code == status.HTTP_200_OK
        results = list_res.json()["results"]
        assert len(results) == 1
        assert results[0]["title"] == "Mine"

    def test_list_subscriptions_filter_by_insights(self):
        other_insight = Insight.objects.create(
            query=browser_filtered_pageview_query(), team=self.team, created_by=self.user
        )
        first_id = self._create_subscription(title="First").json()["id"]
        second_id = self._create_subscription(title="Second", insight=other_insight.id).json()["id"]

        both = self.client.get(
            f"/api/projects/{self.team.id}/subscriptions/",
            {"insights": f"{self.insight.id},{other_insight.id}"},
        )
        assert both.status_code == status.HTTP_200_OK
        assert {r["id"] for r in both.json()["results"]} == {first_id, second_id}

        # The legacy single-ID `insight` param routes through the same filter
        single = self.client.get(
            f"/api/projects/{self.team.id}/subscriptions/",
            {"insight": str(other_insight.id)},
        )
        assert single.status_code == status.HTTP_200_OK
        assert {r["id"] for r in single.json()["results"]} == {second_id}

    @parameterized.expand(
        [
            ("insights_non_numeric_token", "insights", "abc,1"),
            ("insights_superscript_digit", "insights", "²"),
            ("insights_empty", "insights", ","),
            ("insight_non_numeric", "insight", "abc"),
            ("dashboard_tiles_non_numeric", "dashboard_tiles", "abc"),
            ("dashboard_non_numeric", "dashboard", "abc"),
        ]
    )
    def test_list_subscriptions_rejects_invalid_id_filters(self, _name, param, value):
        # Invalid tokens must 400 rather than being silently dropped (a typo would
        # otherwise quietly narrow results) or raising an unhandled 500.
        res = self.client.get(f"/api/projects/{self.team.id}/subscriptions/", {param: value})
        assert res.status_code == status.HTTP_400_BAD_REQUEST
        assert res.json()["attr"] == param

    def _insight(self, **kwargs) -> Insight:
        return Insight.objects.create(
            query=browser_filtered_pageview_query(), team=self.team, created_by=self.user, **kwargs
        )

    def test_list_subscriptions_filter_by_dashboard_tiles(self):
        # The filter resolves the dashboard's tile insights server-side, so it returns subscriptions on
        # tiled insights without the client passing any insight IDs (fixes the overview's flaky Insights tab).
        tiled_insight = self._insight()
        self.dashboard.tiles.create(insight=tiled_insight)
        on_tile_id = self._create_subscription(title="On tile", insight=tiled_insight.id).json()["id"]

        # A tiled insight that has since been soft-deleted must drop out (mirrors the old client-side guard).
        deleted_insight = self._insight()
        self.dashboard.tiles.create(insight=deleted_insight)
        self._create_subscription(title="On deleted insight", insight=deleted_insight.id)
        deleted_insight.deleted = True
        deleted_insight.save()

        # A subscription on an insight that is not a tile of this dashboard must be excluded.
        self._create_subscription(title="Off dashboard", insight=self._insight().id)

        res = self.client.get(f"/api/projects/{self.team.id}/subscriptions/", {"dashboard_tiles": self.dashboard.id})
        assert res.status_code == status.HTTP_200_OK
        assert {r["id"] for r in res.json()["results"]} == {on_tile_id}

    def test_list_subscriptions_filter_by_dashboard_tiles_empty_dashboard(self):
        # A dashboard with no insight tiles resolves to an empty set rather than erroring.
        self._create_subscription(title="Unrelated", insight=self._insight().id)
        res = self.client.get(f"/api/projects/{self.team.id}/subscriptions/", {"dashboard_tiles": self.dashboard.id})
        assert res.status_code == status.HTTP_200_OK
        assert res.json()["results"] == []

    def test_dashboard_tiles_filter_requires_dashboard_view_access(self):
        # Without a view-access check a member could pass any dashboard ID and enumerate its tiles'
        # subscriptions. Denying object access must 403, not leak the tile set.
        restricted = Dashboard.objects.create(team=self.team, name="Restricted dashboard")
        tiled_insight = self._insight()
        restricted.tiles.create(insight=tiled_insight)
        self._create_subscription(title="On tile", insight=tiled_insight.id)
        self.organization.available_product_features = [
            {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL}
        ]
        self.organization.save(update_fields=["available_product_features"])
        self.organization_membership.level = OrganizationMembership.Level.MEMBER
        self.organization_membership.save(update_fields=["level"])
        AccessControl.objects.create(
            team=self.team,
            resource="dashboard",
            resource_id=str(restricted.id),
            organization_member=self.organization_membership,
            access_level="none",
        )
        cache.clear()

        res = self.client.get(f"/api/projects/{self.team.id}/subscriptions/", {"dashboard_tiles": restricted.id})

        assert res.status_code == status.HTTP_403_FORBIDDEN, res.content

    def test_dashboard_tiles_filter_rejects_other_teams_dashboard(self):
        # A dashboard from another team must 404-style reject (team scoping), never resolve its tiles.
        other_team = Team.objects.create(organization=self.organization, name="Other")
        other_dashboard = Dashboard.objects.create(team=other_team, name="Theirs")
        res = self.client.get(f"/api/projects/{self.team.id}/subscriptions/", {"dashboard_tiles": other_dashboard.id})
        assert res.status_code == status.HTTP_400_BAD_REQUEST
        assert res.json().get("attr") == "dashboard_tiles"

    @parameterized.expand(
        [
            ("invalid_created_by", "created_by", "not-a-uuid", "created_by"),
            ("invalid_target_type", "target_type", "not_a_channel", "target_type"),
            ("invalid_insights", "insights", "abc,def", "insights"),
        ],
        name_func=lambda f, _n, p: f"{f.__name__}__{p.args[0]}",
    )
    def test_list_subscriptions_invalid_list_query_param_returns_400(self, _case_label, param, value, expected_attr):
        res = self.client.get(f"/api/projects/{self.team.id}/subscriptions/", {param: value})
        assert res.status_code == status.HTTP_400_BAD_REQUEST
        assert res.json().get("attr") == expected_attr

    def test_list_subscriptions_search_matches_insight_name(self):
        named_insight = Insight.objects.create(
            query=browser_filtered_pageview_query(),
            team=self.team,
            created_by=self.user,
            name="UniqueInsightNameForSearchTest",
        )
        match_res = self._create_subscription(insight=named_insight.id, title="DifferentTitle")
        assert match_res.status_code == status.HTTP_201_CREATED
        self._create_subscription(title="Noise")

        list_res = self.client.get(
            f"/api/projects/{self.team.id}/subscriptions/", {"search": "UniqueInsightNameForSearchTest"}
        )
        assert list_res.status_code == status.HTTP_200_OK
        results = list_res.json()["results"]
        assert len(results) == 1
        assert results[0]["title"] == "DifferentTitle"

    @parameterized.expand(
        [("slack",), ("email",)],
        name_func=lambda f, _n, p: f"{f.__name__}__{p.args[0]}",
    )
    def test_list_subscriptions_filter_by_target_type(self, target_type):
        if target_type == "slack":
            self._create_subscription(title="Email sub")
            slack_integration = Integration.objects.create(team=self.team, kind="slack", config={})
            create_res = self._create_subscription(
                title="Slack sub",
                target_type="slack",
                target_value="C1234|#general",
                integration_id=slack_integration.id,
            )
        else:
            create_res = self._create_subscription(title="Email only sub")
        assert create_res.status_code == status.HTTP_201_CREATED
        sub_id = create_res.json()["id"]

        filtered = self.client.get(f"/api/projects/{self.team.id}/subscriptions/", {"target_type": target_type})
        assert filtered.status_code == status.HTTP_200_OK
        results = filtered.json()["results"]
        assert len(results) == 1
        assert results[0]["id"] == sub_id
        assert results[0]["target_type"] == target_type

    def test_patch_enabled_field(self):
        subscription = Subscription.objects.create(
            team=self.team,
            target_type="email",
            target_value="vasco@posthog.com",
            frequency="daily",
            start_date=timezone.now(),
            insight=self.insight,
            title="t",
        )
        response = self.client.patch(
            f"/api/projects/{self.team.id}/subscriptions/{subscription.id}/",
            {"enabled": False},
            format="json",
        )
        assert response.status_code == 200, response.content
        assert response.json()["enabled"] is False
        subscription.refresh_from_db()
        assert subscription.enabled is False

    def test_re_enable_resets_stale_next_delivery_date(self):
        # Without this reset the scheduler's `next_delivery_date__lte=now` filter
        # picks the sub up on its next tick and fires a second delivery right
        # after the immediate SUBSCRIPTION_CHANGE confirmation.
        subscription = Subscription.objects.create(
            team=self.team,
            created_by=self.user,
            target_type="email",
            target_value="vasco@posthog.com",
            frequency="daily",
            start_date=timezone.now(),
            insight=self.insight,
            title="t",
            enabled=False,
        )
        stale_date = timezone.now() - timedelta(days=3)
        Subscription.objects.filter(pk=subscription.pk).update(next_delivery_date=stale_date)

        with patch("products.subscriptions.backend.logic.subscription_writes.sync_connect") as temporal_mock:
            temporal_mock.return_value.start_workflow = AsyncMock()
            response = self.client.patch(
                f"/api/projects/{self.team.id}/subscriptions/{subscription.id}/",
                {"enabled": True},
                format="json",
            )

        assert response.status_code == 200, response.content
        subscription.refresh_from_db()
        assert subscription.enabled is True
        assert subscription.next_delivery_date is not None
        assert subscription.next_delivery_date > timezone.now()
        # Re-enabling infers a confirmation delivery; the date reset must still run so the
        # scheduler doesn't fire a second, stale-dated delivery right after it.
        temporal_mock.return_value.start_workflow.assert_called_once()

    @parameterized.expand(
        [
            # `until_date` already in the past → no future occurrence.
            ("until_date_in_past", {"until_date": -1}),
            # `count=2` deliveries already consumed at start_date and start_date+1d.
            ("count_exhausted", {"count": 2}),
        ]
    )
    def test_re_enable_rejects_when_rrule_exhausted(self, _label, schedule_kwargs):
        # Both exhaustion modes land `next_delivery_date=None` via
        # `set_next_delivery_date()`, the scheduler `__lte=now` filter excludes
        # nulls, and the sub would silently never schedule again.
        kwargs = dict(schedule_kwargs)
        if "until_date" in kwargs:
            kwargs["until_date"] = timezone.now() + timedelta(days=kwargs["until_date"])
        subscription = Subscription.objects.create(
            team=self.team,
            created_by=self.user,
            target_type="email",
            target_value="vasco@posthog.com",
            frequency="daily",
            start_date=timezone.now() - timedelta(days=10),
            insight=self.insight,
            title="t",
            enabled=False,
            **kwargs,
        )

        response = self.client.patch(
            f"/api/projects/{self.team.id}/subscriptions/{subscription.id}/",
            {"enabled": True},
            format="json",
        )

        assert response.status_code == 400, response.content
        assert "reached its end date" in str(response.json())
        subscription.refresh_from_db()
        assert subscription.enabled is False  # rejected pre-write

    def test_patch_rrule_into_exhausted_state_is_rejected(self):
        # Path 2 of the silent-fail family: editing an active sub's schedule into
        # an exhausted state. `Subscription.save()` would call
        # `set_next_delivery_date()` and land `next_delivery_date=None`.
        subscription = Subscription.objects.create(
            team=self.team,
            target_type="email",
            target_value="vasco@posthog.com",
            frequency="daily",
            start_date=timezone.now() - timedelta(days=10),
            insight=self.insight,
            title="t",
            enabled=True,
        )

        response = self.client.patch(
            f"/api/projects/{self.team.id}/subscriptions/{subscription.id}/",
            {"until_date": (timezone.now() - timedelta(days=1)).isoformat()},
            format="json",
        )

        assert response.status_code == 400, response.content
        assert "reached its end date" in str(response.json())
        subscription.refresh_from_db()
        assert subscription.next_delivery_date is not None  # unchanged

    def test_create_rejects_when_rrule_already_exhausted(self):
        # Symmetric hole at create-time: a brand-new sub with `until_date` in the
        # past would land `next_delivery_date=None` and silently never schedule.
        response = self._create_subscription(
            start_date="2020-01-01T00:00:00",
            until_date="2020-01-02T00:00:00",
        )
        assert response.status_code == 400, response.content
        assert "reached its end date" in str(response.json())

    def test_re_enable_with_extended_until_date_is_allowed(self):
        # User extending their schedule in the same PATCH that re-enables — the
        # candidate-rrule check honors the new `until_date` and lets it through.
        subscription = Subscription.objects.create(
            team=self.team,
            created_by=self.user,
            target_type="email",
            target_value="vasco@posthog.com",
            frequency="daily",
            start_date=timezone.now() - timedelta(days=10),
            until_date=timezone.now() - timedelta(days=1),
            insight=self.insight,
            title="t",
            enabled=False,
        )

        response = self.client.patch(
            f"/api/projects/{self.team.id}/subscriptions/{subscription.id}/",
            {"enabled": True, "until_date": (timezone.now() + timedelta(days=30)).isoformat()},
            format="json",
        )

        assert response.status_code == 200, response.content
        subscription.refresh_from_db()
        assert subscription.enabled is True
        # Scheduler-visible invariant: `next_delivery_date` must be a future timestamp,
        # not None — that's what the candidate-rrule validation defends.
        assert subscription.next_delivery_date is not None
        assert subscription.next_delivery_date > timezone.now()

    def test_get_returns_enabled_field(self):
        subscription = Subscription.objects.create(
            team=self.team,
            target_type="email",
            target_value="vasco@posthog.com",
            frequency="daily",
            start_date=timezone.now(),
            insight=self.insight,
            title="t",
        )
        response = self.client.get(f"/api/projects/{self.team.id}/subscriptions/{subscription.id}/")
        assert response.status_code == 200, response.content
        assert response.json()["enabled"] is True

    @parameterized.expand(
        [
            # No edit fires a confirmation delivery unless send_test_now is set — not a meta-only edit,
            # not a redundant toggle, and (unlike before) not a bare re-enable either.
            ("enabled_field_edit_no_send", True, {"title": "renamed"}, False),
            ("redundant_enable", True, {"enabled": True}, False),
            ("disable_enabled", True, {"enabled": False}, False),
            ("redundant_disable", False, {"enabled": False}, False),
            ("enable_disabled_inferred_send", False, {"enabled": True}, True),
            ("enable_disabled_with_opt_out", False, {"enabled": True, "send_test_now": False}, False),
        ]
    )
    def test_patch_workflow_trigger_for_enabled_field(
        self, _label, initial_enabled, patch_payload, expect_workflow_called
    ):
        subscription = Subscription.objects.create(
            team=self.team,
            created_by=self.user,
            target_type="email",
            target_value="vasco@posthog.com",
            frequency="daily",
            start_date=timezone.now(),
            insight=self.insight,
            title="t",
            enabled=initial_enabled,
        )
        with patch("products.subscriptions.backend.logic.subscription_writes.sync_connect") as temporal_mock:
            temporal_mock.return_value.start_workflow = AsyncMock()
            response = self.client.patch(
                f"/api/projects/{self.team.id}/subscriptions/{subscription.id}/",
                patch_payload,
                format="json",
            )
            assert response.status_code == 200, response.content
            if expect_workflow_called:
                temporal_mock.return_value.start_workflow.assert_called_once()
            else:
                temporal_mock.return_value.start_workflow.assert_not_called()


class TestSubscriptionFreeTierLimit(APILicensedTest):
    # creation is blocked for free orgs at/over their limit;
    # edits and deletes are always allowed; paid orgs are never blocked.
    insight: Insight = None  # type: ignore

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.insight = Insight.objects.create(
            filters={"events": [{"id": "$pageview"}]},
            team=cls.team,
            created_by=cls.user,
        )

    def setUp(self):
        super().setUp()
        self._sync_connect_patcher = patch("products.subscriptions.backend.logic.subscription_writes.sync_connect")
        self.mock_sync = self._sync_connect_patcher.start()
        self.mock_temporal_client = MagicMock()
        self.mock_temporal_client.start_workflow = AsyncMock()
        self.mock_sync.return_value = self.mock_temporal_client
        self.addCleanup(self._sync_connect_patcher.stop)

    def _minimal_payload(self, **overrides):
        base = {
            "insight": self.insight.id,
            "target_type": "email",
            "target_value": "a@b.com",
            "frequency": "daily",
            "interval": 1,
            "start_date": "2022-01-01T00:00:00",
        }
        base.update(overrides)
        return base

    def _seed_subscriptions(self, count: int) -> list[Subscription]:
        return [
            Subscription.objects.create(
                team=self.team,
                insight=self.insight,
                target_type="email",
                target_value=f"seed-{i}@b.com",
                frequency="daily",
                interval=1,
                start_date=datetime(2022, 1, 1, tzinfo=UTC),
                title=f"seeded {i}",
                created_by=self.user,
            )
            for i in range(count)
        ]

    @pytest.mark.skip_on_multitenancy
    def test_free_org_can_create_up_to_limit_then_6th_is_blocked(self):
        # each of the first 5 returns 201; 6th returns 400.

        self.organization.available_product_features = []
        self.organization.save()

        for i in range(SUBSCRIPTION_COUNT_ALLOWED_ON_FREE_TIER):
            response = self.client.post(
                f"/api/projects/{self.team.id}/subscriptions/",
                self._minimal_payload(target_value=f"user{i}@b.com"),
            )
            assert response.status_code == status.HTTP_201_CREATED, (
                f"subscription {i + 1} should be created, got {response.status_code}: {response.content}"
            )

        response = self.client.post(
            f"/api/projects/{self.team.id}/subscriptions/",
            self._minimal_payload(target_value="sixth@b.com"),
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
        data = response.json()
        assert data.get("attr") == "subscription", data
        assert str(SUBSCRIPTION_COUNT_ALLOWED_ON_FREE_TIER) in data.get("detail", ""), (
            f"Expected limit number in error message, got: {data}"
        )

    @pytest.mark.skip_on_multitenancy
    def test_free_org_at_limit_patch_is_not_blocked(self):
        # edits must always be allowed, even at/over the limit.
        self.organization.available_product_features = []
        self.organization.save()

        existing = self._seed_subscriptions(SUBSCRIPTION_COUNT_ALLOWED_ON_FREE_TIER)
        subscription_id = existing[0].id

        response = self.client.patch(
            f"/api/projects/{self.team.id}/subscriptions/{subscription_id}/",
            {"title": "updated title"},
        )
        assert response.status_code == status.HTTP_200_OK, response.content
        assert response.json()["title"] == "updated title"

    @pytest.mark.skip_on_multitenancy
    def test_free_org_soft_delete_recovers_slot(self):
        # deleting one frees a slot, so a subsequent POST succeeds.
        self.organization.available_product_features = []
        self.organization.save()

        existing = self._seed_subscriptions(SUBSCRIPTION_COUNT_ALLOWED_ON_FREE_TIER)
        subscription_to_delete = existing[0].id

        # Soft-delete one subscription
        self.client.patch(
            f"/api/projects/{self.team.id}/subscriptions/{subscription_to_delete}/",
            {"deleted": True},
        )

        # Now only 4 active remain — a new POST should succeed
        response = self.client.post(
            f"/api/projects/{self.team.id}/subscriptions/",
            self._minimal_payload(target_value="recovered@b.com"),
        )
        assert response.status_code == status.HTTP_201_CREATED, response.content

    @pytest.mark.skip_on_multitenancy
    def test_free_org_restore_blocked_when_at_limit(self):
        # restoring a soft-deleted subscription re-occupies a slot, so it must
        # respect the cap — otherwise soft-delete + create + restore bypasses it.
        self.organization.available_product_features = []
        self.organization.save()

        existing = self._seed_subscriptions(SUBSCRIPTION_COUNT_ALLOWED_ON_FREE_TIER)
        to_restore = existing[0]

        # Soft-delete one (4 active), then refill to the cap with a fresh POST.
        delete_response = self.client.patch(
            f"/api/projects/{self.team.id}/subscriptions/{to_restore.id}/",
            {"deleted": True},
        )
        assert delete_response.status_code == status.HTTP_200_OK, delete_response.content
        response = self.client.post(
            f"/api/projects/{self.team.id}/subscriptions/",
            self._minimal_payload(target_value="refill@b.com"),
        )
        assert response.status_code == status.HTTP_201_CREATED, response.content

        # Now at the cap again — restoring the deleted one would push to 6.
        response = self.client.patch(
            f"/api/projects/{self.team.id}/subscriptions/{to_restore.id}/",
            {"deleted": False},
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
        assert response.json().get("attr") == "subscription", response.json()

    @pytest.mark.skip_on_multitenancy
    def test_free_org_restore_allowed_when_under_limit(self):
        # with a free slot available, restoring a soft-deleted subscription succeeds.
        self.organization.available_product_features = []
        self.organization.save()

        existing = self._seed_subscriptions(SUBSCRIPTION_COUNT_ALLOWED_ON_FREE_TIER)
        to_restore = existing[0]

        delete_response = self.client.patch(
            f"/api/projects/{self.team.id}/subscriptions/{to_restore.id}/",
            {"deleted": True},
        )
        assert delete_response.status_code == status.HTTP_200_OK, delete_response.content

        # 4 active remain — restoring brings it back to 5, within the cap.
        response = self.client.patch(
            f"/api/projects/{self.team.id}/subscriptions/{to_restore.id}/",
            {"deleted": False},
        )
        assert response.status_code == status.HTTP_200_OK, response.content
        assert response.json()["deleted"] is False

    def test_paid_org_can_create_beyond_free_tier_limit(self):
        # licensed org (enterprise, no numeric cap) can create 7+ subscriptions.
        # APILicensedTest provides an enterprise license with AvailableFeature.SUBSCRIPTIONS,
        # no numeric limit — so check_subscription_limit returns None.
        for i in range(7):
            response = self.client.post(
                f"/api/projects/{self.team.id}/subscriptions/",
                self._minimal_payload(target_value=f"paid{i}@b.com"),
            )
            assert response.status_code == status.HTTP_201_CREATED, (
                f"subscription {i + 1} failed for paid org: {response.status_code} {response.content}"
            )


class TestSubscriptionDeliveryAPI(APILicensedTest):
    subscription: Subscription = None  # type: ignore
    insight: Insight = None  # type: ignore

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.insight = Insight.objects.create(
            query=default_pageview_query(),
            team=cls.team,
            created_by=cls.user,
        )
        cls.subscription = Subscription.objects.create(
            team=cls.team,
            insight=cls.insight,
            created_by=cls.user,
            target_type="email",
            target_value="test@posthog.com",
            frequency="weekly",
            interval=1,
            start_date=datetime(2022, 1, 1, 0, 0, 0, tzinfo=UTC),
            title="Test Sub",
        )

    def _create_delivery(self, **kwargs):
        params = {
            "subscription": self.subscription,
            "team": self.team,
            "temporal_workflow_id": f"wf-{kwargs.get('idempotency_key', 'default')}",
            "idempotency_key": "default-key",
            "trigger_type": "scheduled",
            "target_type": "email",
            "target_value": "test@posthog.com",
            "status": SubscriptionDelivery.Status.COMPLETED,
        }
        params.update(kwargs)
        return SubscriptionDelivery.objects.create(**params)

    def _create_ai_subscription(self) -> Subscription:
        return Subscription.objects.create(
            team=self.team,
            created_by=self.user,
            prompt="Weekly growth recap",
            target_type="email",
            target_value="ai@posthog.com",
            frequency="weekly",
            interval=1,
            start_date=datetime(2022, 1, 1, 0, 0, 0, tzinfo=UTC),
            title="AI Sub",
        )

    def _restrict_query_access(self) -> None:
        # Demote the owner (owners bypass access controls) to a member with an explicit query "none"
        # row so they fall below the read level required to see AI-generated report content.
        self.organization.available_product_features = [
            {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL}
        ]
        self.organization.save(update_fields=["available_product_features"])
        self.organization_membership.level = OrganizationMembership.Level.MEMBER
        self.organization_membership.save(update_fields=["level"])
        AccessControl.objects.create(
            team=self.team,
            resource="query",
            resource_id=None,
            organization_member=self.organization_membership,
            access_level="none",
        )
        cache.clear()

    @parameterized.expand(
        [
            # The delivered report is query-derived only for AI prompt subscriptions, so its content —
            # including the ai_report_diagnostics generated HogQL — is hidden from a query-restricted
            # member there, but insight deliveries (no prompt) and members who keep query access still
            # see the full snapshot.
            ("ai_restricted", True, True, True),
            ("ai_with_access", True, False, False),
            ("insight_restricted", False, True, False),
        ]
    )
    def test_ai_delivery_report_hidden_without_query_access(self, _name, is_ai, restrict, expect_hidden):
        subscription = self._create_ai_subscription() if is_ai else self.subscription
        generated_hogql = "SELECT count() FROM events"
        # The safe error message on a failed step is query-derived too, so it is scrubbed with the diagnostics.
        scrubbed_error_message = "Unable to resolve field 'adoption_rate'"
        query_error_code = "hogql_resolution_error"
        query_failure_error = {
            "type": AI_REPORT_QUERY_FAILURE_TYPE,
            "code": query_error_code,
            "message": "The query the AI generated failed to run (ResolutionError), so the report could not be computed.",
            "details": [
                {
                    "type": "ResolutionError",
                    "code": query_error_code,
                    "message": scrubbed_error_message,
                }
            ],
        }
        content_snapshot: dict = {"insights": [{"id": 1, "name": "Secret", "query_results": [[1, 2, 3]]}]}
        if is_ai:
            # AI deliveries also persist the rendered report and per-step query diagnostics; the
            # diagnostics embed the generated HogQL, which must never reach a query-restricted caller.
            content_snapshot[AI_REPORT_SNAPSHOT_KEY] = "# Weekly report"
            content_snapshot[AI_REPORT_DIAGNOSTICS_KEY] = [
                {"description": "weekly signups", "hogql": generated_hogql, "ok": True, "error_type": None},
                {
                    "description": "adoption",
                    "hogql": "SELECT bad",
                    "ok": False,
                    "error_type": "ResolutionError",
                    "error_code": query_error_code,
                    "human_readable_error": scrubbed_error_message,
                },
            ]
            content_snapshot[AI_REPORT_PROMPT_SNAPSHOT_KEY] = "Weekly growth recap"
            content_snapshot[AI_REPORT_QUERY_PLAN_STATUS_KEY] = AIQueryPlanStatus.FROZEN.value
            content_snapshot[AI_REPORT_CHARTS_KEY] = [
                {"export_asset_id": 4321, "title": "weekly signups", "step_index": 0}
            ]
        delivery = SubscriptionDelivery.objects.create(
            subscription=subscription,
            team=self.team,
            temporal_workflow_id="wf-report",
            idempotency_key="report-key",
            trigger_type="scheduled",
            target_type="email",
            target_value="ai@posthog.com",
            status=SubscriptionDelivery.Status.COMPLETED,
            content_snapshot=content_snapshot,
            change_summary="Signups up 20% week over week",
            recipient_results=[{"recipient": "ai@posthog.com", "status": "success"}],
            error=query_failure_error if is_ai else None,
        )
        if restrict:
            self._restrict_query_access()

        response = self.client.get(
            f"/api/environments/{self.team.id}/subscriptions/{subscription.id}/deliveries/{delivery.id}/"
        )
        assert response.status_code == status.HTTP_200_OK, response.json()
        data = response.json()
        if expect_hidden:
            assert data["content_snapshot"] == {}
            assert data["change_summary"] is None
            # The query-derived report and diagnostics are scrubbed per-field; the generated HogQL
            # must not appear at all (defence-in-depth across content_snapshot and the typed fields).
            assert data[AI_REPORT_SNAPSHOT_KEY] is None
            assert data[AI_REPORT_DIAGNOSTICS_KEY] is None
            assert data[AI_REPORT_CHARTS_KEY] is None
            assert generated_hogql not in str(data)
            assert query_error_code not in str(data)
            assert scrubbed_error_message not in str(data)
            assert data["error"] == {
                "type": AI_REPORT_QUERY_FAILURE_TYPE,
                "message": "The report could not be computed.",
            }
            # The prompt is user-authored (not query-derived) and already readable on the parent
            # subscription, so it stays visible even for a query-restricted caller.
            assert data[AI_REPORT_PROMPT_SNAPSHOT_KEY] == "Weekly growth recap"
            assert data["ai_query_plan_status"] == AIQueryPlanStatus.FROZEN.value
            # The list endpoint shares the same get_serializer_context path, so it scrubs too.
            list_response = self.client.get(
                f"/api/environments/{self.team.id}/subscriptions/{subscription.id}/deliveries/"
            )
            assert list_response.status_code == status.HTTP_200_OK, list_response.json()
            row = next(r for r in list_response.json()["results"] if r["id"] == str(delivery.id))
            assert row["content_snapshot"] == {}
            assert row["change_summary"] is None
            assert row[AI_REPORT_SNAPSHOT_KEY] is None
            assert row[AI_REPORT_DIAGNOSTICS_KEY] is None
            assert row[AI_REPORT_CHARTS_KEY] is None
            assert row[AI_REPORT_PROMPT_SNAPSHOT_KEY] == "Weekly growth recap"
            assert row["ai_query_plan_status"] == AIQueryPlanStatus.FROZEN.value
            assert generated_hogql not in str(row)
            assert query_error_code not in str(row)
            assert scrubbed_error_message not in str(row)
            assert row["error"] == {
                "type": AI_REPORT_QUERY_FAILURE_TYPE,
                "message": "The report could not be computed.",
            }
        else:
            assert data["content_snapshot"]["insights"][0]["name"] == "Secret"
            assert data["change_summary"] == "Signups up 20% week over week"
            if is_ai:
                # A query-access caller on an AI delivery legitimately receives the report and the
                # diagnostics (including the generated HogQL) — the intended debugging surface.
                assert data[AI_REPORT_SNAPSHOT_KEY] == "# Weekly report"
                assert data[AI_REPORT_DIAGNOSTICS_KEY][0]["hogql"] == generated_hogql
                assert data[AI_REPORT_DIAGNOSTICS_KEY][1]["error_code"] == query_error_code
                # The safe error message on the failed step is part of the query-access debugging surface.
                assert data[AI_REPORT_DIAGNOSTICS_KEY][1]["human_readable_error"] == scrubbed_error_message
                assert data[AI_REPORT_PROMPT_SNAPSHOT_KEY] == "Weekly growth recap"
                assert data["ai_query_plan_status"] == AIQueryPlanStatus.FROZEN.value
                assert data["error"] == query_failure_error
                # The typed fields are the contract: the report must not be shipped twice, so the
                # AI keys are stripped from content_snapshot (the non-AI scaffold stays intact).
                assert data[AI_REPORT_CHARTS_KEY] == [
                    {"export_asset_id": 4321, "title": "weekly signups", "step_index": 0}
                ]
                assert AI_REPORT_SNAPSHOT_KEY not in data["content_snapshot"]
                assert AI_REPORT_DIAGNOSTICS_KEY not in data["content_snapshot"]
                assert AI_REPORT_PROMPT_SNAPSHOT_KEY not in data["content_snapshot"]
                assert AI_REPORT_QUERY_PLAN_STATUS_KEY not in data["content_snapshot"]
                assert AI_REPORT_CHARTS_KEY not in data["content_snapshot"]
        # Delivery metadata stays visible regardless — only the query-derived report is scrubbed.
        assert data["status"] == "completed"
        assert data["recipient_results"] == [{"recipient": "ai@posthog.com", "status": "success"}]

    @parameterized.expand(
        [
            (
                "report_prompt_and_diagnostics",
                {
                    AI_REPORT_SNAPSHOT_KEY: "# Report",
                    AI_REPORT_PROMPT_SNAPSHOT_KEY: "Weekly growth recap",
                    AI_REPORT_DIAGNOSTICS_KEY: [
                        {"description": "d", "hogql": "SELECT 1", "ok": True, "error_type": None}
                    ],
                    AI_REPORT_QUERY_PLAN_STATUS_KEY: AIQueryPlanStatus.FROZEN.value,
                },
                "# Report",
                "Weekly growth recap",
                [{"description": "d", "hogql": "SELECT 1", "ok": True, "error_type": None}],
                AIQueryPlanStatus.FROZEN.value,
            ),
            # Deliveries created before prompt/diagnostics snapshotting only carry the report.
            ("report_without_prompt", {AI_REPORT_SNAPSHOT_KEY: "# Report"}, "# Report", None, None, None),
            ("absent_keys", {}, None, None, None, None),
            (
                "invalid_values",
                {
                    AI_REPORT_SNAPSHOT_KEY: 123,
                    AI_REPORT_PROMPT_SNAPSHOT_KEY: "",
                    AI_REPORT_QUERY_PLAN_STATUS_KEY: "unexpected",
                },
                None,
                None,
                None,
                None,
            ),
        ]
    )
    def test_delivery_exposes_ai_report_fields(
        self, _name, snapshot, expected_report, expected_prompt, expected_diagnostics, expected_query_plan_status
    ):
        delivery = self._create_delivery(idempotency_key=f"ai-fields-{_name}", content_snapshot=snapshot)

        response = self.client.get(
            f"/api/environments/{self.team.id}/subscriptions/{self.subscription.id}/deliveries/{delivery.id}/"
        )
        assert response.status_code == status.HTTP_200_OK, response.json()
        data = response.json()
        assert data[AI_REPORT_SNAPSHOT_KEY] == expected_report
        assert data[AI_REPORT_PROMPT_SNAPSHOT_KEY] == expected_prompt
        assert data[AI_REPORT_DIAGNOSTICS_KEY] == expected_diagnostics
        assert data["ai_query_plan_status"] == expected_query_plan_status
        # The typed fields are the contract — the AI keys are stripped from content_snapshot so the
        # report is not shipped twice (the snapshot stays a dict, just without the AI keys).
        for ai_key in (
            AI_REPORT_SNAPSHOT_KEY,
            AI_REPORT_PROMPT_SNAPSHOT_KEY,
            AI_REPORT_DIAGNOSTICS_KEY,
            AI_REPORT_QUERY_PLAN_STATUS_KEY,
        ):
            assert ai_key not in data["content_snapshot"]
        # The list endpoint serves the delivery history table, so it must expose the same fields.
        list_response = self.client.get(
            f"/api/environments/{self.team.id}/subscriptions/{self.subscription.id}/deliveries/"
        )
        assert list_response.status_code == status.HTTP_200_OK, list_response.json()
        row = next(r for r in list_response.json()["results"] if r["id"] == str(delivery.id))
        assert row[AI_REPORT_SNAPSHOT_KEY] == expected_report
        assert row[AI_REPORT_PROMPT_SNAPSHOT_KEY] == expected_prompt
        assert row[AI_REPORT_DIAGNOSTICS_KEY] == expected_diagnostics
        assert row["ai_query_plan_status"] == expected_query_plan_status
        for ai_key in (
            AI_REPORT_SNAPSHOT_KEY,
            AI_REPORT_PROMPT_SNAPSHOT_KEY,
            AI_REPORT_DIAGNOSTICS_KEY,
            AI_REPORT_QUERY_PLAN_STATUS_KEY,
        ):
            assert ai_key not in row["content_snapshot"]

    def test_can_list_deliveries(self):
        d1 = self._create_delivery(idempotency_key="key-1")
        d2 = self._create_delivery(idempotency_key="key-2")

        response = self.client.get(f"/api/environments/{self.team.id}/subscriptions/{self.subscription.id}/deliveries/")
        assert response.status_code == status.HTTP_200_OK
        results = response.json()["results"]
        assert len(results) == 2
        ids = {r["id"] for r in results}
        assert ids == {str(d1.id), str(d2.id)}

    def test_can_retrieve_single_delivery(self):
        delivery = self._create_delivery(
            idempotency_key="retrieve-key",
            recipient_results=[{"recipient": "test@posthog.com", "status": "success"}],
            content_snapshot={
                "dashboard": None,
                "insights": [{"id": 1, "name": "Test", "short_id": "abc"}],
                "total_insight_count": 1,
            },
            error={"message": "something failed", "type": "RuntimeError"},
        )

        response = self.client.get(
            f"/api/environments/{self.team.id}/subscriptions/{self.subscription.id}/deliveries/{delivery.id}/"
        )
        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        assert data["id"] == str(delivery.id)
        assert data["status"] == "completed"
        assert data["recipient_results"] == [{"recipient": "test@posthog.com", "status": "success"}]
        assert data["error"]["message"] == "something failed"
        assert data["content_snapshot"]["insights"][0]["name"] == "Test"

    def test_deliveries_are_read_only(self):
        delivery = self._create_delivery(idempotency_key="readonly-key")

        response = self.client.post(
            f"/api/environments/{self.team.id}/subscriptions/{self.subscription.id}/deliveries/",
            {"status": "failed"},
        )
        assert response.status_code == status.HTTP_405_METHOD_NOT_ALLOWED

        response = self.client.patch(
            f"/api/environments/{self.team.id}/subscriptions/{self.subscription.id}/deliveries/{delivery.id}/",
            {"status": "failed"},
        )
        assert response.status_code == status.HTTP_405_METHOD_NOT_ALLOWED

    def test_deliveries_scoped_to_subscription(self):
        other_subscription = Subscription.objects.create(
            team=self.team,
            insight=self.insight,
            created_by=self.user,
            target_type="email",
            target_value="other@posthog.com",
            frequency="daily",
            interval=1,
            start_date=datetime(2022, 1, 1, 0, 0, 0, tzinfo=UTC),
            title="Other Sub",
        )
        self._create_delivery(idempotency_key="this-sub")
        self._create_delivery(
            idempotency_key="other-sub",
            subscription=other_subscription,
        )

        response = self.client.get(f"/api/environments/{self.team.id}/subscriptions/{self.subscription.id}/deliveries/")
        assert response.status_code == status.HTTP_200_OK
        results = response.json()["results"]
        assert len(results) == 1
        assert results[0]["subscription"] == self.subscription.id

    def test_deliveries_ordered_by_created_at_desc(self):
        d1 = self._create_delivery(idempotency_key="older")
        d2 = self._create_delivery(idempotency_key="newer")

        response = self.client.get(f"/api/environments/{self.team.id}/subscriptions/{self.subscription.id}/deliveries/")
        results = response.json()["results"]
        assert results[0]["id"] == str(d2.id)
        assert results[1]["id"] == str(d1.id)

    @parameterized.expand(
        [(s,) for s in SubscriptionDelivery.Status],
        name_func=lambda f, _n, p: f"{f.__name__}__{p.args[0].value}",
    )
    def test_deliveries_filter_by_status(self, filter_status):
        other_status = next(s for s in SubscriptionDelivery.Status if s != filter_status)
        self._create_delivery(idempotency_key=f"other-{other_status.value}", status=other_status)
        self._create_delivery(idempotency_key=f"match-{filter_status.value}", status=filter_status)

        base = f"/api/environments/{self.team.id}/subscriptions/{self.subscription.id}/deliveries/"
        response = self.client.get(base, {"status": filter_status})
        assert response.status_code == status.HTTP_200_OK
        results = response.json()["results"]
        assert len(results) == 1
        assert results[0]["status"] == filter_status

    def test_deliveries_invalid_status_filter_returns_400(self):
        self._create_delivery(idempotency_key="any")
        response = self.client.get(
            f"/api/environments/{self.team.id}/subscriptions/{self.subscription.id}/deliveries/",
            {"status": "not-a-status"},
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    @pytest.mark.skip_on_multitenancy
    def test_free_org_can_access_deliveries_without_premium_feature(self):
        self.organization.available_product_features = []
        self.organization.save()
        response = self.client.get(f"/api/environments/{self.team.id}/subscriptions/{self.subscription.id}/deliveries/")
        assert response.status_code == status.HTTP_200_OK

    def test_deliveries_available_on_project_path(self):
        self._create_delivery(idempotency_key="legacy-test")
        response = self.client.get(f"/api/projects/{self.team.id}/subscriptions/{self.subscription.id}/deliveries/")
        assert response.status_code == status.HTTP_200_OK

    def test_retrieve_delivery_not_found_when_row_belongs_to_different_subscription(self):
        other = Subscription.objects.create(
            team=self.team,
            insight=self.insight,
            created_by=self.user,
            target_type="email",
            target_value="other@posthog.com",
            frequency="daily",
            interval=1,
            start_date=datetime(2022, 1, 1, 0, 0, 0, tzinfo=UTC),
            title="Other",
        )
        delivery_on_other = self._create_delivery(
            idempotency_key="other-sub-delivery",
            subscription=other,
        )
        response = self.client.get(
            f"/api/environments/{self.team.id}/subscriptions/{self.subscription.id}/deliveries/{delivery_on_other.id}/"
        )
        assert response.status_code == status.HTTP_404_NOT_FOUND

    def test_retrieve_delivery_not_found_for_unknown_primary_key(self):
        unknown_id = uuid4()
        while SubscriptionDelivery.objects.filter(pk=unknown_id).exists():
            unknown_id = uuid4()
        response = self.client.get(
            f"/api/environments/{self.team.id}/subscriptions/{self.subscription.id}/deliveries/{unknown_id}/"
        )
        assert response.status_code == status.HTTP_404_NOT_FOUND

    @patch("products.subscriptions.backend.presentation.views.SubscriptionDeliveryCursorPagination.page_size", 2)
    def test_deliveries_list_cursor_pagination(self):
        self._create_delivery(idempotency_key="page-a")
        self._create_delivery(idempotency_key="page-b")
        self._create_delivery(idempotency_key="page-c")

        base = f"/api/environments/{self.team.id}/subscriptions/{self.subscription.id}/deliveries/"
        first = self.client.get(base)
        assert first.status_code == status.HTTP_200_OK
        body = first.json()
        assert len(body["results"]) == 2
        assert body["previous"] is None
        assert body["next"] is not None

        second = self.client.get(body["next"])
        assert second.status_code == status.HTTP_200_OK
        body2 = second.json()
        assert len(body2["results"]) == 1
        assert body2["next"] is None

        first_ids = {row["id"] for row in body["results"]}
        second_ids = {row["id"] for row in body2["results"]}
        assert first_ids.isdisjoint(second_ids)
        assert first_ids | second_ids == {
            str(d.id) for d in SubscriptionDelivery.objects.filter(subscription=self.subscription)
        }

        back = self.client.get(body2["previous"])
        assert back.status_code == status.HTTP_200_OK
        assert [row["id"] for row in back.json()["results"]] == [row["id"] for row in body["results"]]

        # Rows that share the cursor value need a stable order, or a page boundary skips or repeats them.
        self._create_delivery(idempotency_key="page-d")
        self._create_delivery(idempotency_key="page-e")
        SubscriptionDelivery.objects.filter(subscription=self.subscription).update(
            created_at=datetime(2024, 1, 1, tzinfo=UTC)
        )
        pages = [self.client.get(base).json()]
        # Bounded, so a cursor that never advances fails instead of hanging.
        while pages[-1]["next"] and len(pages) <= 5:
            pages.append(self.client.get(pages[-1]["next"]).json())
        assert [page["count"] for page in pages] == [5, 5, 5]
        listed = [row["id"] for page in pages for row in page["results"]]
        assert sorted(listed) == sorted(
            str(d.id) for d in SubscriptionDelivery.objects.filter(subscription=self.subscription)
        )

    def test_summaries_list_completed_summaries_across_subscriptions_on_the_source(self):
        second_subscription = Subscription.objects.create(
            team=self.team,
            insight=self.insight,
            created_by=self.user,
            target_type="slack",
            target_value="C123|#general",
            frequency="daily",
            interval=1,
            start_date=datetime(2022, 1, 1, 0, 0, 0, tzinfo=UTC),
            title="Second Sub",
        )
        deleted_subscription = Subscription.objects.create(
            team=self.team,
            insight=self.insight,
            created_by=self.user,
            target_type="email",
            target_value="test@posthog.com",
            frequency="daily",
            interval=1,
            start_date=datetime(2022, 1, 1, 0, 0, 0, tzinfo=UTC),
            deleted=True,
        )
        other_insight = Insight.objects.create(query=default_pageview_query(), team=self.team, created_by=self.user)
        other_subscription = Subscription.objects.create(
            team=self.team,
            insight=other_insight,
            created_by=self.user,
            target_type="email",
            target_value="test@posthog.com",
            frequency="daily",
            interval=1,
            start_date=datetime(2022, 1, 1, 0, 0, 0, tzinfo=UTC),
        )
        start = datetime(2026, 1, 1, tzinfo=UTC)

        def delivery(
            key: str, days: int, subscription: Subscription | None = None, insight: Insight | None = None, **kwargs
        ) -> SubscriptionDelivery:
            subscription = subscription or self.subscription
            sent_for_id = insight.id if insight else subscription.insight_id
            row = self._create_delivery(
                idempotency_key=key,
                subscription=subscription,
                content_snapshot={"insights": [{"id": sent_for_id}]},
                **kwargs,
            )
            SubscriptionDelivery.objects.filter(pk=row.pk).update(created_at=start + timedelta(days=days))
            return row

        first = delivery("first", 0, change_summary="First summary")
        delivery("failed", 1, status=SubscriptionDelivery.Status.FAILED, change_summary="Failed summary")
        delivery("no-summary", 2)
        delivery("empty-summary", 3, change_summary="")
        latest = delivery("latest", 7, change_summary="Latest summary")
        other_channel = delivery("second-sub", 5, subscription=second_subscription, change_summary="Slack summary")
        delivery("deleted-sub", 6, subscription=deleted_subscription, change_summary="Deleted summary")
        delivery("other-insight", 6, subscription=other_subscription, change_summary="Other summary")
        delivery("sent-before-source-change", 1, insight=other_insight, change_summary="Previous source summary")

        response = self.client.get(
            f"/api/projects/{self.team.id}/subscriptions/summaries/", {"insight": self.insight.id}
        )

        assert response.status_code == status.HTTP_200_OK, response.json()
        results = response.json()["results"]
        assert [row["id"] for row in results] == [str(latest.id), str(other_channel.id), str(first.id)]
        assert results[0]["change_summary"] == "Latest summary"
        assert results[0]["subscription_title"] == "Test Sub"
        assert results[0]["period_start"] == "2026-01-04T00:00:00Z"
        assert results[1]["subscription"] == second_subscription.id
        assert results[2]["period_start"] is None

    @parameterized.expand(
        [
            ("neither source", {}),
            ("both sources", {"insight": 1, "dashboard": 1}),
            ("non integer", {"insight": "abc"}),
        ]
    )
    def test_summaries_reject_an_invalid_source(self, _name, params):
        response = self.client.get(f"/api/projects/{self.team.id}/subscriptions/summaries/", params)

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()

    @parameterized.expand(
        [
            ("another team's dashboard", "dashboard", True, False),
            ("another team's insight", "insight", True, False),
            ("deleted insight", "insight", False, True),
        ]
    )
    def test_summaries_for_a_source_out_of_reach_are_not_found(self, _name, source_type, other_team, deleted):
        team = Team.objects.create(organization=self.organization, name="Other") if other_team else self.team
        if source_type == "dashboard":
            source_id = Dashboard.objects.create(team=team, name="Unreachable dashboard").id
        else:
            source_id = Insight.objects.create(
                query=default_pageview_query(), team=team, created_by=self.user, deleted=deleted
            ).id

        response = self.client.get(f"/api/projects/{self.team.id}/subscriptions/summaries/", {source_type: source_id})

        assert response.status_code == status.HTTP_404_NOT_FOUND, response.json()


class TestSubscriptionFreeTierAccess(APILicensedTest):
    # free-tier orgs can retrieve subscriptions and read deliveries without a premium gate.
    insight: Insight = None  # type: ignore
    subscription: Subscription = None  # type: ignore

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.insight = Insight.objects.create(
            filters={"events": [{"id": "$pageview"}]},
            team=cls.team,
            created_by=cls.user,
        )
        cls.subscription = Subscription.objects.create(
            team=cls.team,
            insight=cls.insight,
            created_by=cls.user,
            target_type="email",
            target_value="free@example.com",
            frequency="weekly",
            interval=1,
            start_date=datetime(2022, 1, 1, 0, 0, 0, tzinfo=UTC),
            title="Free Tier Sub",
        )

    def _make_free_org(self):
        self.organization.available_product_features = []
        self.organization.save()

    @pytest.mark.skip_on_multitenancy
    def test_free_org_can_retrieve_subscription(self):
        self._make_free_org()
        response = self.client.get(f"/api/projects/{self.team.id}/subscriptions/{self.subscription.id}/")
        assert response.status_code == status.HTTP_200_OK
        assert response.json()["id"] == self.subscription.id

    @pytest.mark.skip_on_multitenancy
    def test_free_org_can_list_deliveries(self):
        self._make_free_org()
        SubscriptionDelivery.objects.create(
            subscription=self.subscription,
            team=self.team,
            temporal_workflow_id="wf-free-access-test",
            idempotency_key="free-access-key",
            trigger_type="scheduled",
            target_type="email",
            target_value="free@example.com",
            status=SubscriptionDelivery.Status.COMPLETED,
        )
        response = self.client.get(f"/api/environments/{self.team.id}/subscriptions/{self.subscription.id}/deliveries/")
        assert response.status_code == status.HTTP_200_OK


@patch("products.subscriptions.backend.logic.subscription_writes.sync_connect")
@patch("products.subscriptions.backend.logic.subscription_writes.posthoganalytics.feature_enabled", return_value=True)
@patch("products.subscriptions.backend.logic.subscription_writes.is_cloud", return_value=True)
class TestAISubscriptionAPI(APILicensedTest):
    def _enable_ai(self):
        self.organization.is_ai_data_processing_approved = True
        self.organization.save(update_fields=["is_ai_data_processing_approved"])

    def _make_ai_payload(self, **overrides):
        payload = {
            "prompt": "What are the biggest event gains week-over-week?",
            "target_type": "email",
            "target_value": "ai@posthog.com",
            "frequency": "weekly",
            "interval": 1,
            "start_date": "2022-01-01T00:00:00",
            "title": "Weekly AI report",
        }
        payload.update(overrides)
        return payload

    def _mock_temporal(self, mock_sync):
        mock_client = MagicMock()
        mock_client.start_workflow = AsyncMock()
        mock_sync.return_value = mock_client
        return mock_client

    def _scoped_key_headers(self, scopes: list[str]) -> dict[str, str]:
        raw_key = generate_random_token_personal()
        PersonalAPIKey.objects.create(
            label=f"scoped-{uuid4().hex[:8]}",
            user=self.user,
            secure_value=hash_key_value(raw_key),
            scopes=scopes,
        )
        return {"authorization": f"Bearer {raw_key}"}

    def _insight_payload(self) -> dict:
        insight = Insight.objects.create(team=self.team, created_by=self.user)
        return {
            "insight": insight.id,
            "target_type": "email",
            "target_value": "insight@posthog.com",
            "frequency": "weekly",
            "interval": 1,
            "start_date": "2022-01-01T00:00:00",
            "title": "Insight sub",
        }

    def _create_subscription_for(self, resource_kind: str) -> int:
        if resource_kind == "ai_prompt":
            self._enable_ai()
            payload = self._make_ai_payload()
        else:
            payload = self._insight_payload()
        created = self.client.post(f"/api/projects/{self.team.id}/subscriptions", payload)
        assert created.status_code == status.HTTP_201_CREATED, created.json()
        return created.json()["id"]

    @parameterized.expand(
        [
            # AI prompt subscriptions run HogQL, so a scoped key needs query:read on top of
            # subscription:write; insight subscriptions carry no prompt and are unaffected.
            ("ai_without_query_read", "ai_prompt", ["subscription:write"], status.HTTP_403_FORBIDDEN),
            ("ai_with_query_read", "ai_prompt", ["subscription:write", "query:read"], status.HTTP_201_CREATED),
            ("insight_without_query_read", "insight", ["subscription:write"], status.HTTP_201_CREATED),
        ]
    )
    def test_scoped_key_create_requires_query_read_only_for_ai(
        self, mock_is_cloud, mock_flag, mock_sync, _name, resource_kind, scopes, expected_status
    ):
        self._mock_temporal(mock_sync)
        if resource_kind == "ai_prompt":
            self._enable_ai()
            payload = self._make_ai_payload()
        else:
            payload = self._insight_payload()
        response = self.client.post(
            f"/api/projects/{self.team.id}/subscriptions",
            payload,
            headers=self._scoped_key_headers(scopes),
        )
        assert response.status_code == expected_status, response.json()

    @parameterized.expand(
        [
            # Mutating or test-delivering an existing AI subscription re-runs the HogQL pipeline,
            # so it needs query:read too; the same actions on an insight subscription do not.
            ("patch_ai_without", "ai_prompt", "patch", ["subscription:write"], status.HTTP_403_FORBIDDEN),
            ("patch_ai_with", "ai_prompt", "patch", ["subscription:write", "query:read"], status.HTTP_200_OK),
            ("deliver_ai_without", "ai_prompt", "test_delivery", ["subscription:write"], status.HTTP_403_FORBIDDEN),
            (
                "deliver_ai_with",
                "ai_prompt",
                "test_delivery",
                ["subscription:write", "query:read"],
                status.HTTP_202_ACCEPTED,
            ),
            ("deliver_insight", "insight", "test_delivery", ["subscription:write"], status.HTTP_202_ACCEPTED),
        ]
    )
    def test_scoped_key_existing_subscription_requires_query_read_only_for_ai(
        self, mock_is_cloud, mock_flag, mock_sync, _name, resource_kind, action, scopes, expected_status
    ):
        self._mock_temporal(mock_sync)
        cache.clear()  # avoid test-delivery throttle state leaking across parameterized cases
        sub_id = self._create_subscription_for(resource_kind)
        headers = self._scoped_key_headers(scopes)
        if action == "patch":
            response = self.client.patch(
                f"/api/projects/{self.team.id}/subscriptions/{sub_id}",
                {"title": "Updated title"},
                headers=headers,
            )
        else:
            response = self.client.post(
                f"/api/projects/{self.team.id}/subscriptions/{sub_id}/test-delivery/",
                headers=headers,
            )
        assert response.status_code == expected_status, response.json()

    @parameterized.expand(
        [
            ("missing", None, AIQueryPlanStatus.NOT_FROZEN),
            ("non_object", [], AIQueryPlanStatus.NOT_FROZEN),
            (
                "valid",
                {"version": AI_QUERY_PLAN_VERSION, "plan": VALID_AI_QUERY_PLAN},
                AIQueryPlanStatus.FROZEN,
            ),
            (
                "stale",
                {"version": AI_QUERY_PLAN_VERSION - 1, "plan": {}},
                AIQueryPlanStatus.PLANNER_UPDATED,
            ),
            (
                "boolean_version",
                {"version": True, "plan": VALID_AI_QUERY_PLAN},
                AIQueryPlanStatus.NOT_FROZEN,
            ),
            (
                "floating_version",
                {"version": float(AI_QUERY_PLAN_VERSION), "plan": VALID_AI_QUERY_PLAN},
                AIQueryPlanStatus.NOT_FROZEN,
            ),
            (
                "malformed_current",
                {"version": AI_QUERY_PLAN_VERSION, "plan": {}},
                AIQueryPlanStatus.NOT_FROZEN,
            ),
            (
                "malformed_relevant_events",
                {
                    "version": AI_QUERY_PLAN_VERSION,
                    "plan": VALID_AI_QUERY_PLAN,
                    "relevant_events": [123],
                },
                AIQueryPlanStatus.NOT_FROZEN,
            ),
        ]
    )
    def test_retrieve_exposes_query_plan_status(
        self,
        mock_is_cloud: MagicMock,
        mock_flag: MagicMock,
        mock_sync: MagicMock,
        _name: str,
        stored: object,
        expected: AIQueryPlanStatus,
    ) -> None:
        self._mock_temporal(mock_sync)
        sub_id = self._create_subscription_for("ai_prompt")
        Subscription.objects.filter(id=sub_id).update(ai_query_plan=stored)

        response = self.client.get(f"/api/projects/{self.team.id}/subscriptions/{sub_id}/")

        assert response.status_code == status.HTTP_200_OK
        assert response.json()["ai_query_plan_status"] == expected.value

    @parameterized.expand(
        [
            (
                "prompt_change_clears_plan",
                {},
                {"prompt": "A completely different question about retention?"},
                False,
                AIQueryPlanStatus.NOT_FROZEN.value,
            ),
            (
                "enabling_images_clears_plan",
                {"include_images": False},
                {"delivery_config": {"include_images": True}},
                False,
                AIQueryPlanStatus.NOT_FROZEN.value,
            ),
            (
                "disabling_images_keeps_plan",
                {"include_images": True},
                {"delivery_config": {"include_images": False}},
                True,
                AIQueryPlanStatus.FROZEN.value,
            ),
            ("title_change_keeps_plan", {}, {"title": "Renamed"}, True, AIQueryPlanStatus.FROZEN.value),
        ]
    )
    def test_edits_that_require_replanning_invalidate_frozen_query_plan(
        self, mock_is_cloud, mock_flag, mock_sync, _name, delivery_config, body, plan_survives, expected_status
    ):
        self._mock_temporal(mock_sync)
        frozen = {
            "version": AI_QUERY_PLAN_VERSION,
            "plan": VALID_AI_QUERY_PLAN,
        }
        sub_id = self._create_subscription_for("ai_prompt")
        Subscription.objects.filter(id=sub_id).update(ai_query_plan=frozen, delivery_config=delivery_config)

        response = self.client.patch(f"/api/projects/{self.team.id}/subscriptions/{sub_id}", body)
        assert response.status_code == status.HTTP_200_OK, response.json()

        assert Subscription.objects.get(id=sub_id).ai_query_plan == (frozen if plan_survives else None)
        assert response.json()["ai_query_plan_status"] == expected_status

    def test_orm_prompt_edit_also_invalidates_frozen_query_plan(self, mock_is_cloud, mock_flag, mock_sync):
        # The invalidation lives on Subscription.save() (not the serializer), so ORM-path edits —
        # management commands, future code — can't leave a plan answering the old prompt.
        self._mock_temporal(mock_sync)
        sub_id = self._create_subscription_for("ai_prompt")
        Subscription.objects.filter(id=sub_id).update(ai_query_plan={"version": 1, "plan": {}})

        sub = Subscription.objects.get(id=sub_id)
        sub.prompt = "A different question entirely?"
        sub.save()

        sub.refresh_from_db()
        assert sub.ai_query_plan is None

    def _enable_access_control_feature(self) -> None:
        self.organization.available_product_features = [
            {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL}
        ]
        self.organization.save(update_fields=["available_product_features"])

    def _restrict_query_access(self) -> None:
        # Demote the session user from owner (which bypasses AC) to member, enable the
        # ACCESS_CONTROL feature, and write an explicit query "none" row so they fall below
        # the read level required to run AI HogQL.
        self._enable_access_control_feature()
        self.organization_membership.level = OrganizationMembership.Level.MEMBER
        self.organization_membership.save(update_fields=["level"])
        AccessControl.objects.create(
            team=self.team,
            resource="query",
            resource_id=None,
            organization_member=self.organization_membership,
            access_level="none",
        )
        # Drop any access-control state cached on a prior request in the same test.
        cache.clear()

    @parameterized.expand(
        [
            # The query-read gate fires only for AI prompt subscriptions (which run HogQL);
            # insight subscriptions carry no prompt and stay unaffected for a restricted member.
            ("create_ai", "ai_prompt", "create", status.HTTP_403_FORBIDDEN),
            ("deliver_ai", "ai_prompt", "test_delivery", status.HTTP_403_FORBIDDEN),
            ("create_insight", "insight", "create", status.HTTP_201_CREATED),
            ("deliver_insight", "insight", "test_delivery", status.HTTP_202_ACCEPTED),
        ]
    )
    def test_session_query_restricted_member(
        self, mock_is_cloud, mock_flag, mock_sync, _name, resource_kind, flow, expected_status
    ):
        self._mock_temporal(mock_sync)
        if flow == "create":
            if resource_kind == "ai_prompt":
                self._enable_ai()
                payload = self._make_ai_payload()
            else:
                payload = self._insight_payload()
            self._restrict_query_access()
            response = self.client.post(f"/api/projects/{self.team.id}/subscriptions", payload)
        else:
            sub_id = self._create_subscription_for(resource_kind)
            self._restrict_query_access()
            response = self.client.post(f"/api/projects/{self.team.id}/subscriptions/{sub_id}/test-delivery/")
        assert response.status_code == expected_status, response.json()

    @parameterized.expand(
        [
            # A query:read SCOPE on a personal key is a capability flag, not proof of query RBAC — a
            # restricted member can freely mint one. The RBAC gate must fire for token auth too, not
            # just session auth, so AI writes are blocked; insight writes carry no prompt and stay allowed.
            ("create_ai", "ai_prompt", "create", status.HTTP_403_FORBIDDEN),
            ("deliver_ai", "ai_prompt", "test_delivery", status.HTTP_403_FORBIDDEN),
            ("create_insight", "insight", "create", status.HTTP_201_CREATED),
            ("deliver_insight", "insight", "test_delivery", status.HTTP_202_ACCEPTED),
        ]
    )
    def test_scoped_key_query_restricted_member(
        self, mock_is_cloud, mock_flag, mock_sync, _name, resource_kind, flow, expected_status
    ):
        self._mock_temporal(mock_sync)
        cache.clear()  # avoid test-delivery throttle state leaking across parameterized cases
        headers = self._scoped_key_headers(["subscription:write", "query:read"])
        if flow == "create":
            if resource_kind == "ai_prompt":
                self._enable_ai()
                payload = self._make_ai_payload()
            else:
                payload = self._insight_payload()
            self._restrict_query_access()
            response = self.client.post(f"/api/projects/{self.team.id}/subscriptions", payload, headers=headers)
        else:
            sub_id = self._create_subscription_for(resource_kind)
            self._restrict_query_access()
            response = self.client.post(
                f"/api/projects/{self.team.id}/subscriptions/{sub_id}/test-delivery/", headers=headers
            )
        assert response.status_code == expected_status, response.json()

    @parameterized.expand(
        [
            # The owner bypasses access controls; a plain member with no explicit query row keeps
            # the default "editor" level. Both clear the read gate, so the create path must not regress.
            ("owner", False),
            ("member_without_query_restriction", True),
        ]
    )
    def test_session_unrestricted_user_can_create_ai(self, mock_is_cloud, mock_flag, mock_sync, _name, as_member):
        self._enable_ai()
        self._mock_temporal(mock_sync)
        if as_member:
            self._enable_access_control_feature()
            self.organization_membership.level = OrganizationMembership.Level.MEMBER
            self.organization_membership.save(update_fields=["level"])
            cache.clear()
        response = self.client.post(
            f"/api/projects/{self.team.id}/subscriptions",
            self._make_ai_payload(),
        )
        assert response.status_code == status.HTTP_201_CREATED, response.json()

    def test_creates_ai_subscription(self, mock_is_cloud, mock_flag, mock_sync):
        self._enable_ai()
        self._mock_temporal(mock_sync)
        response = self.client.post(
            f"/api/projects/{self.team.id}/subscriptions",
            self._make_ai_payload(),
        )
        assert response.status_code == status.HTTP_201_CREATED, response.json()
        data = response.json()
        assert data["resource_type"] == "ai_prompt"
        assert data["ai_query_plan_status"] == AIQueryPlanStatus.NOT_FROZEN.value
        assert data["prompt"] == "What are the biggest event gains week-over-week?"
        assert data["insight"] is None
        assert data["dashboard"] is None

    @parameterized.expand([("project", False), ("legacy_environment", True)])
    def test_create_and_read_mixed_contexts(self, mock_is_cloud, mock_flag, mock_sync, _name, through_environment):
        self._enable_ai()
        self._mock_temporal(mock_sync)
        request_team = (
            Team.objects.create(organization=self.organization, parent_team=self.team, name="Environment")
            if through_environment
            else self.team
        )
        route = "environments" if through_environment else "projects"
        dashboard = Dashboard.objects.create(team=request_team, name="Growth overview", created_by=self.user)
        insight = Insight.objects.create(
            team=request_team,
            created_by=self.user,
            name="Weekly signups",
            short_id="signup12",
        )

        created = self.client.post(
            f"/api/{route}/{request_team.id}/subscriptions",
            self._make_ai_payload(contexts=[{"dashboard_id": dashboard.id}, {"insight_id": insight.id}]),
        )

        assert created.status_code == status.HTTP_201_CREATED, created.json()
        assert created.json()["contexts"] == [
            {"dashboard_id": dashboard.id, "dashboard_name": "Growth overview"},
            {"insight_id": insight.id, "insight_short_id": "signup12", "insight_name": "Weekly signups"},
        ]
        retrieved = self.client.get(f"/api/{route}/{request_team.id}/subscriptions/{created.json()['id']}")
        assert retrieved.status_code == status.HTTP_200_OK, retrieved.json()
        assert retrieved.json()["contexts"] == created.json()["contexts"]
        assert set(
            SubscriptionContext.objects.for_team(request_team.id)
            .filter(subscription_id=created.json()["id"])
            .values_list("team_id", flat=True)
        ) == {self.team.id}

    @parameterized.expand(
        [
            (
                "dashboard",
                lambda self, team: (
                    {
                        "dashboard_id": Dashboard.objects.create(
                            team=team, name="Foreign dashboard", created_by=self.user
                        ).id
                    },
                    "Foreign dashboard",
                ),
            ),
            (
                "insight",
                lambda self, team: (
                    {"insight_id": Insight.objects.create(team=team, name="Foreign insight", created_by=self.user).id},
                    "Foreign insight",
                ),
            ),
        ]
    )
    def test_read_omits_a_malformed_cross_team_context(
        self, mock_is_cloud, mock_flag, mock_sync, _name, context_factory
    ):
        self._enable_ai()
        self._mock_temporal(mock_sync)
        created = self.client.post(
            f"/api/projects/{self.team.id}/subscriptions",
            self._make_ai_payload(send_test_now=False),
        )
        other_team = Team.objects.create(organization=self.organization, name="Other project")
        context_fields, foreign_name = context_factory(self, other_team)
        SubscriptionContext.objects.for_team(self.team.id).bulk_create(
            [
                SubscriptionContext(
                    team_id=self.team.id,
                    subscription_id=created.json()["id"],
                    **context_fields,
                )
            ]
        )

        retrieved = self.client.get(f"/api/projects/{self.team.id}/subscriptions/{created.json()['id']}")

        assert retrieved.status_code == status.HTTP_200_OK, retrieved.json()
        assert retrieved.json()["contexts"] == []
        assert foreign_name not in retrieved.content.decode()

        updated = self.client.patch(
            f"/api/projects/{self.team.id}/subscriptions/{created.json()['id']}",
            {"contexts": [], "send_test_now": False},
        )

        assert updated.status_code == status.HTTP_200_OK, updated.json()
        assert (
            SubscriptionContext.objects.for_team(self.team.id)
            .filter(subscription_id=created.json()["id"], **context_fields)
            .exists()
        )

    @parameterized.expand(
        [
            ("dashboard", lambda self: self._context_dashboard()),
            (
                "insight",
                lambda self: Insight.objects.create(team=self.team, created_by=self.user, name="Deleted insight"),
            ),
        ]
    )
    def test_patch_empty_contexts_clears_a_soft_deleted_context(
        self, mock_is_cloud, mock_flag, mock_sync, _name, target_factory
    ):
        self._enable_ai()
        self._mock_temporal(mock_sync)
        target = target_factory(self)
        identifier = "dashboard_id" if isinstance(target, Dashboard) else "insight_id"
        created = self.client.post(
            f"/api/projects/{self.team.id}/subscriptions",
            self._make_ai_payload(contexts=[{identifier: target.id}], send_test_now=False),
        )
        target.deleted = True
        target.save(update_fields=["deleted"])

        updated = self.client.patch(
            f"/api/projects/{self.team.id}/subscriptions/{created.json()['id']}",
            {"contexts": [], "send_test_now": False},
        )

        assert updated.status_code == status.HTTP_200_OK, updated.json()
        assert updated.json()["contexts"] == []
        assert (
            not SubscriptionContext.objects.for_team(self.team.id).filter(subscription_id=created.json()["id"]).exists()
        )

        target.deleted = False
        target.save(update_fields=["deleted"])
        retrieved = self.client.get(f"/api/projects/{self.team.id}/subscriptions/{created.json()['id']}")
        assert retrieved.status_code == status.HTTP_200_OK, retrieved.json()
        assert retrieved.json()["contexts"] == []

    def test_patch_omitting_contexts_preserves_them(self, mock_is_cloud, mock_flag, mock_sync):
        self._enable_ai()
        self._mock_temporal(mock_sync)
        dashboard = Dashboard.objects.create(team=self.team, name="Growth", created_by=self.user)
        created = self.client.post(
            f"/api/projects/{self.team.id}/subscriptions",
            self._make_ai_payload(contexts=[{"dashboard_id": dashboard.id}], send_test_now=False),
        )
        dashboard.deleted = True
        dashboard.save(update_fields=["deleted"])

        updated = self.client.patch(
            f"/api/projects/{self.team.id}/subscriptions/{created.json()['id']}",
            {"title": "Renamed", "send_test_now": False},
        )

        assert updated.status_code == status.HTTP_200_OK, updated.json()
        assert updated.json()["contexts"] == []

        dashboard.deleted = False
        dashboard.save(update_fields=["deleted"])
        retrieved = self.client.get(f"/api/projects/{self.team.id}/subscriptions/{created.json()['id']}")
        assert retrieved.status_code == status.HTTP_200_OK, retrieved.json()
        assert retrieved.json()["contexts"] == [{"dashboard_id": dashboard.id, "dashboard_name": "Growth"}]

    def test_patch_empty_contexts_clears_them(self, mock_is_cloud, mock_flag, mock_sync):
        self._enable_ai()
        self._mock_temporal(mock_sync)
        dashboard = Dashboard.objects.create(team=self.team, name="Growth", created_by=self.user)
        created = self.client.post(
            f"/api/projects/{self.team.id}/subscriptions",
            self._make_ai_payload(contexts=[{"dashboard_id": dashboard.id}], send_test_now=False),
        )

        updated = self.client.patch(
            f"/api/projects/{self.team.id}/subscriptions/{created.json()['id']}",
            {"contexts": [], "send_test_now": False},
        )

        assert updated.status_code == status.HTTP_200_OK, updated.json()
        assert updated.json()["contexts"] == []
        assert (
            not SubscriptionContext.objects.for_team(self.team.id).filter(subscription_id=created.json()["id"]).exists()
        )

    def test_patch_contexts_replaces_the_complete_collection(self, mock_is_cloud, mock_flag, mock_sync):
        self._enable_ai()
        self._mock_temporal(mock_sync)
        old_dashboard = Dashboard.objects.create(team=self.team, name="Old", created_by=self.user)
        new_insight = Insight.objects.create(team=self.team, created_by=self.user, name="New", short_id="new12345")
        created = self.client.post(
            f"/api/projects/{self.team.id}/subscriptions",
            self._make_ai_payload(contexts=[{"dashboard_id": old_dashboard.id}], send_test_now=False),
        )
        old_dashboard.deleted = True
        old_dashboard.save(update_fields=["deleted"])

        updated = self.client.patch(
            f"/api/projects/{self.team.id}/subscriptions/{created.json()['id']}",
            {"contexts": [{"insight_id": new_insight.id}], "send_test_now": False},
        )

        old_dashboard.deleted = False
        old_dashboard.save(update_fields=["deleted"])
        retrieved = self.client.get(f"/api/projects/{self.team.id}/subscriptions/{created.json()['id']}")

        assert updated.status_code == status.HTTP_200_OK, updated.json()
        assert retrieved.status_code == status.HTTP_200_OK, retrieved.json()
        assert retrieved.json()["contexts"] == [
            {"insight_id": new_insight.id, "insight_short_id": "new12345", "insight_name": "New"}
        ]
        assert (
            SubscriptionContext.objects.for_team(self.team.id).filter(subscription_id=created.json()["id"]).count() == 1
        )

    @parameterized.expand(
        [
            (
                "more_than_three",
                lambda self: [
                    {"dashboard_id": Dashboard.objects.create(team=self.team, name=str(index)).id} for index in range(4)
                ],
            ),
            ("duplicate", lambda self: [{"dashboard_id": self._context_dashboard().id}] * 2),
            ("both_identifiers", lambda self: [{"dashboard_id": 1, "insight_id": 1}]),
            ("neither_identifier", lambda self: [{}]),
            (
                "cross_team",
                lambda self: [
                    {
                        "dashboard_id": Dashboard.objects.create(
                            team=Team.objects.create(organization=self.organization, name="Other"), name="Foreign"
                        ).id
                    }
                ],
            ),
            ("deleted", lambda self: [{"dashboard_id": self._context_dashboard(deleted=True).id}]),
        ]
    )
    def test_rejects_invalid_contexts(self, mock_is_cloud, mock_flag, mock_sync, _name, contexts_factory):
        self._enable_ai()
        self._mock_temporal(mock_sync)

        response = self.client.post(
            f"/api/projects/{self.team.id}/subscriptions",
            self._make_ai_payload(contexts=contexts_factory(self)),
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        assert response.json()["attr"].split("__", 1)[0] == "contexts"

    def _context_dashboard(self, **kwargs) -> Dashboard:
        return Dashboard.objects.create(team=self.team, name="Context dashboard", created_by=self.user, **kwargs)

    def test_rejects_contexts_on_traditional_subscriptions(self, mock_is_cloud, mock_flag, mock_sync):
        self._mock_temporal(mock_sync)
        context = self._context_dashboard()
        insight = Insight.objects.create(team=self.team, created_by=self.user)

        response = self.client.post(
            f"/api/projects/{self.team.id}/subscriptions",
            {
                **self._insight_payload(),
                "insight": insight.id,
                "contexts": [{"dashboard_id": context.id}],
            },
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        assert response.json()["attr"] == "contexts"

    def test_accepts_an_empty_contexts_list_on_a_traditional_subscription(self, mock_is_cloud, mock_flag, mock_sync):
        self._mock_temporal(mock_sync)
        created = self.client.post(f"/api/projects/{self.team.id}/subscriptions", self._insight_payload())
        assert created.status_code == status.HTTP_201_CREATED, created.json()

        response = self.client.patch(
            f"/api/projects/{self.team.id}/subscriptions/{created.json()['id']}",
            {"title": "Renamed", "contexts": [], "send_test_now": False},
        )

        assert response.status_code == status.HTTP_200_OK, response.json()
        assert response.json()["title"] == "Renamed"

    def test_context_replacement_rolls_back_subscription_and_rows(self, mock_is_cloud, mock_flag, mock_sync):
        self._enable_ai()
        self._mock_temporal(mock_sync)
        old_dashboard = self._context_dashboard()
        first_new = Insight.objects.create(team=self.team, created_by=self.user, name="First")
        second_new = Insight.objects.create(team=self.team, created_by=self.user, name="Second")
        created = self.client.post(
            f"/api/projects/{self.team.id}/subscriptions",
            self._make_ai_payload(contexts=[{"dashboard_id": old_dashboard.id}], send_test_now=False),
        )
        subscription = Subscription.objects.get(id=created.json()["id"])
        Subscription.objects.filter(id=subscription.id).update(ai_query_plan={"version": 1, "plan": {}})
        original_save = SubscriptionContext.save
        saves = 0

        def fail_second_save(context: SubscriptionContext, *args, **kwargs):
            nonlocal saves
            saves += 1
            if saves == 2:
                raise RuntimeError("forced context write failure")
            return original_save(context, *args, **kwargs)

        with (
            patch.object(SubscriptionContext, "save", autospec=True, side_effect=fail_second_save),
            patch("posthog.event_usage.posthoganalytics.capture") as mock_capture,
        ):
            response = self.client.patch(
                f"/api/projects/{self.team.id}/subscriptions/{subscription.id}",
                {
                    "title": "Must roll back",
                    "contexts": [{"insight_id": first_new.id}, {"insight_id": second_new.id}],
                },
            )

        assert response.status_code == status.HTTP_500_INTERNAL_SERVER_ERROR
        subscription.refresh_from_db()
        assert subscription.title == "Weekly AI report"
        assert subscription.ai_query_plan == {"version": 1, "plan": {}}
        restored_context = SubscriptionContext.objects.for_team(self.team.id).get(subscription=subscription)
        assert restored_context.dashboard_id == old_dashboard.id
        assert restored_context.insight_id is None
        mock_capture.assert_not_called()

    @parameterized.expand(
        [
            ("changed_set", False, True),
            ("same_set_reordered", True, False),
        ]
    )
    def test_context_set_change_drives_redelivery_without_touching_the_stored_plan(
        self, mock_is_cloud, mock_flag, mock_sync, _name, same_set, expects_delivery
    ):
        self._enable_ai()
        mock_client = self._mock_temporal(mock_sync)
        first = self._context_dashboard()
        second = Insight.objects.create(team=self.team, created_by=self.user, name="Second")
        third = Insight.objects.create(team=self.team, created_by=self.user, name="Third")
        created = self.client.post(
            f"/api/projects/{self.team.id}/subscriptions",
            self._make_ai_payload(
                contexts=[{"dashboard_id": first.id}, {"insight_id": second.id}], send_test_now=False
            ),
        )
        subscription = Subscription.objects.get(id=created.json()["id"])
        frozen_plan = {"version": 1, "plan": {}}
        Subscription.objects.filter(id=subscription.id).update(ai_query_plan=frozen_plan)
        mock_client.start_workflow.reset_mock()
        contexts = (
            [{"insight_id": second.id}, {"dashboard_id": first.id}]
            if same_set
            else [{"dashboard_id": first.id}, {"insight_id": third.id}]
        )

        response = self.client.patch(
            f"/api/projects/{self.team.id}/subscriptions/{subscription.id}", {"contexts": contexts}
        )

        assert response.status_code == status.HTTP_200_OK, response.json()
        subscription.refresh_from_db()
        assert subscription.ai_query_plan == frozen_plan
        assert mock_client.start_workflow.call_count == int(expects_delivery)

    def test_traditional_resource_type_ignores_context_rows(self, mock_is_cloud, mock_flag, mock_sync):
        self._mock_temporal(mock_sync)
        root_insight = Insight.objects.create(team=self.team, created_by=self.user)
        root_dashboard = Dashboard.objects.create(team=self.team, name="Root", created_by=self.user)
        context = self._context_dashboard()
        subscriptions = [
            Subscription.objects.create(
                team=self.team,
                created_by=self.user,
                insight=root_insight,
                target_type="email",
                target_value="a@example.com",
                frequency="weekly",
                start_date=timezone.now(),
            ),
            Subscription.objects.create(
                team=self.team,
                created_by=self.user,
                dashboard=root_dashboard,
                target_type="email",
                target_value="a@example.com",
                frequency="weekly",
                start_date=timezone.now(),
            ),
        ]
        for subscription in subscriptions:
            SubscriptionContext.objects.for_team(self.team.id).create(
                team_id=subscription.team_id, subscription=subscription, dashboard=context
            )

        responses = [
            self.client.get(f"/api/projects/{self.team.id}/subscriptions/{subscription.id}").json()
            for subscription in subscriptions
        ]

        assert [response["resource_type"] for response in responses] == ["insight", "dashboard"]
        assert [response["contexts"] for response in responses] == [[], []]

    def test_context_serialization_prefetches_targets(self, mock_is_cloud, mock_flag, mock_sync):
        self._mock_temporal(mock_sync)
        dashboard = self._context_dashboard()
        insight = Insight.objects.create(team=self.team, created_by=self.user, name="Context insight")
        for index, target in enumerate((dashboard, insight)):
            subscription = Subscription.objects.create(
                team=self.team,
                created_by=self.user,
                prompt=f"Prompt {index}",
                target_type="email",
                target_value="a@example.com",
                frequency="weekly",
                start_date=timezone.now(),
            )
            context_kwargs = {"dashboard": target} if isinstance(target, Dashboard) else {"insight": target}
            SubscriptionContext.objects.for_team(self.team.id).create(
                team_id=self.team.id,
                subscription=subscription,
                **context_kwargs,
            )

        with CaptureQueriesContext(connection) as queries:
            response = self.client.get(f"/api/projects/{self.team.id}/subscriptions")

        assert response.status_code == status.HTTP_200_OK, response.json()
        context_queries = [query["sql"] for query in queries if 'FROM "posthog_subscription_context"' in query["sql"]]
        assert len(context_queries) == 1
        dashboard_target_queries = [query["sql"] for query in queries if 'FROM "posthog_dashboard"' in query["sql"]]
        insight_target_queries = [query["sql"] for query in queries if 'FROM "posthog_insight"' in query["sql"]]
        assert dashboard_target_queries == []
        assert insight_target_queries == []

    def test_create_ai_subscription_persists_trimmed_prompt(self, mock_is_cloud, mock_flag, mock_sync):
        self._enable_ai()
        self._mock_temporal(mock_sync)
        response = self.client.post(
            f"/api/projects/{self.team.id}/subscriptions",
            self._make_ai_payload(prompt="   Weekly growth recap   "),
        )
        assert response.status_code == status.HTTP_201_CREATED, response.json()
        assert response.json()["prompt"] == "Weekly growth recap"

    def test_create_includes_resource_type_in_slo_properties(self, mock_is_cloud, mock_flag, mock_sync):
        # resource_type telemetry rides on the existing subscription-create SLO rather than
        # a separate capture, so the content-kind split lives in one metric/dashboard.
        self._enable_ai()
        self._mock_temporal(mock_sync)
        with patch(
            "products.subscriptions.backend.logic.subscription_writes.slo_operation", wraps=slo_operation
        ) as mock_slo:
            response = self.client.post(
                f"/api/projects/{self.team.id}/subscriptions",
                self._make_ai_payload(),
            )
        assert response.status_code == status.HTTP_201_CREATED, response.json()
        assert mock_slo.call_args is not None, "slo_operation was not called on create"
        properties = mock_slo.call_args.kwargs["properties"]
        assert properties["resource_type"] == "ai_prompt"
        assert properties["target_type"] == "email"
        assert properties["subscription_id"] == response.json()["id"]

    def test_list_filter_by_resource_type_ai_prompt(self, mock_is_cloud, mock_flag, mock_sync):
        self._enable_ai()
        self._mock_temporal(mock_sync)
        ai_res = self.client.post(f"/api/projects/{self.team.id}/subscriptions", self._make_ai_payload())
        assert ai_res.status_code == status.HTTP_201_CREATED, ai_res.json()
        ai_id = ai_res.json()["id"]

        insight = Insight.objects.create(team=self.team, created_by=self.user)
        insight_sub = Subscription.objects.create(
            team=self.team,
            insight=insight,
            target_type="email",
            target_value="insight@posthog.com",
            frequency="weekly",
            interval=1,
            start_date=datetime(2022, 1, 1, tzinfo=UTC),
            title="Insight sub",
            created_by=self.user,
        )

        only_ai = self.client.get(f"/api/projects/{self.team.id}/subscriptions/", {"resource_type": "ai_prompt"})
        assert only_ai.status_code == status.HTTP_200_OK
        ids = {r["id"] for r in only_ai.json()["results"]}
        assert ai_id in ids
        assert insight_sub.id not in ids

    def test_rejects_without_ai_consent(self, mock_is_cloud, mock_flag, mock_sync):
        self._mock_temporal(mock_sync)
        # Orgs are AI-approved by default, so opt out explicitly to exercise the consent gate.
        self.organization.is_ai_data_processing_approved = False
        self.organization.save(update_fields=["is_ai_data_processing_approved"])
        response = self.client.post(
            f"/api/projects/{self.team.id}/subscriptions",
            self._make_ai_payload(),
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "AI data processing" in str(response.json())

    def test_create_gate_evaluates_flag_per_user_without_org_group(self, mock_is_cloud, mock_flag, mock_sync):
        # Early-access gate is person-based so users self-enable via feature previews — the flag
        # must be evaluated for the requesting user's distinct_id, never overridden to the org group.
        self._enable_ai()
        self._mock_temporal(mock_sync)
        response = self.client.post(
            f"/api/projects/{self.team.id}/subscriptions",
            self._make_ai_payload(),
        )
        assert response.status_code == status.HTTP_201_CREATED, response.json()
        gate_calls = [
            c for c in mock_flag.call_args_list if c.args and c.args[0] == SUBSCRIPTION_AI_PROMPT_FEATURE_FLAG_KEY
        ]
        assert gate_calls, "ai-subscriptions flag was never evaluated on create"
        assert gate_calls[-1].args[1] == str(self.user.distinct_id)
        assert gate_calls[-1].kwargs.get("groups") is None

    def test_rejects_when_not_cloud_or_debug(self, mock_is_cloud, mock_flag, mock_sync):
        self._enable_ai()
        mock_is_cloud.return_value = False
        self._mock_temporal(mock_sync)
        with self.settings(DEBUG=False):
            response = self.client.post(
                f"/api/projects/{self.team.id}/subscriptions",
                self._make_ai_payload(),
            )
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "PostHog Cloud" in str(response.json())

    def test_rejects_when_flag_off(self, mock_is_cloud, mock_flag, mock_sync):
        self._enable_ai()
        mock_flag.return_value = False
        self._mock_temporal(mock_sync)
        response = self.client.post(
            f"/api/projects/{self.team.id}/subscriptions",
            self._make_ai_payload(),
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "not enabled for your account" in str(response.json())

    @parameterized.expand(
        [
            # blank prompt → no derivable target → non-field "must target" error
            ("empty_prompt", {"prompt": "   "}, None),
            ("oversize_prompt", {"prompt": "x" * 4001}, "prompt"),
            ("insight_set_too", {"prompt": "ok", "insight": -1}, "insight"),
            ("dashboard_set_too", {"prompt": "ok", "dashboard": -1}, "dashboard"),
        ]
    )
    def test_rejects_invalid_ai_payloads(self, mock_is_cloud, mock_flag, mock_sync, name, overrides, expected_attr):
        self._enable_ai()
        self._mock_temporal(mock_sync)
        if overrides.get("insight") == -1:
            insight = Insight.objects.create(team=self.team, created_by=self.user)
            overrides["insight"] = insight.id
        if overrides.get("dashboard") == -1:
            dashboard = Dashboard.objects.create(team=self.team, created_by=self.user, name="d")
            overrides["dashboard"] = dashboard.id

        response = self.client.post(
            f"/api/projects/{self.team.id}/subscriptions",
            self._make_ai_payload(**overrides),
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        # The kind is derived from the populated target, so a malformed payload reports against
        # the target field that drove the derivation (insight over dashboard over prompt), or a
        # non-field error (attr None) when nothing valid was provided.
        assert response.json()["attr"] == expected_attr, response.json()

    def test_can_update_ai_subscription_prompt(self, mock_is_cloud, mock_flag, mock_sync):
        self._enable_ai()
        mock_client = self._mock_temporal(mock_sync)
        create_resp = self.client.post(
            f"/api/projects/{self.team.id}/subscriptions",
            self._make_ai_payload(),
        )
        sub_id = create_resp.json()["id"]
        mock_client.start_workflow.reset_mock()

        update_resp = self.client.patch(
            f"/api/projects/{self.team.id}/subscriptions/{sub_id}",
            {"prompt": "Show me new error events", "send_test_now": True},
        )
        assert update_resp.status_code == status.HTTP_200_OK, update_resp.json()
        assert update_resp.json()["prompt"] == "Show me new error events"
        # send_test_now on the edit fires the confirmation delivery so recipients see the updated report.
        mock_client.start_workflow.assert_called_once()

    def test_resource_type_is_derived_and_read_only(self, mock_is_cloud, mock_flag, mock_sync):
        # resource_type is derived from the populated target and read-only — a client can
        # neither set it on create nor change it on update.
        self._enable_ai()
        self._mock_temporal(mock_sync)
        insight = Insight.objects.create(team=self.team, short_id="aiins", name="x")
        create_resp = self.client.post(
            f"/api/projects/{self.team.id}/subscriptions",
            {
                # resource_type omitted on purpose — derived from the insight target.
                "insight": insight.id,
                "target_type": "email",
                "target_value": "x@posthog.com",
                "frequency": "weekly",
                "interval": 1,
                "start_date": "2022-01-01T00:00:00",
                "title": "ins",
            },
        )
        assert create_resp.status_code == status.HTTP_201_CREATED, create_resp.json()
        assert create_resp.json()["resource_type"] == "insight"
        sub_id = create_resp.json()["id"]
        # A read-only resource_type in the body is ignored.
        patch_resp = self.client.patch(
            f"/api/projects/{self.team.id}/subscriptions/{sub_id}",
            {"resource_type": "ai_prompt"},
        )
        assert patch_resp.status_code == status.HTTP_200_OK, patch_resp.json()
        assert patch_resp.json()["resource_type"] == "insight"

    @parameterized.expand(
        [
            ("whitespace_prompt", "   "),
            # A NULL prompt (e.g. a row patched directly in the DB) must surface as a 400,
            # not an AttributeError/500: sanitize_prompt treats None as an empty prompt.
            ("none_prompt", None),
        ]
    )
    def test_re_enabling_ai_sub_with_invalid_prompt_is_rejected(
        self, mock_is_cloud, mock_flag, mock_sync, _name, stored_prompt
    ):
        # An auto-disabled AI sub re-enabled via plain PATCH {enabled:true} would
        # just re-disable on the next tick (burning LLM tokens).
        self._enable_ai()
        self._mock_temporal(mock_sync)
        create_resp = self.client.post(
            f"/api/projects/{self.team.id}/subscriptions",
            self._make_ai_payload(),
        )
        sub_id = create_resp.json()["id"]
        Subscription.objects.filter(pk=sub_id).update(enabled=False, prompt=stored_prompt)
        patch_resp = self.client.patch(
            f"/api/projects/{self.team.id}/subscriptions/{sub_id}",
            {"enabled": True},
        )
        assert patch_resp.status_code == status.HTTP_400_BAD_REQUEST, patch_resp.json()
        assert "prompt" in str(patch_resp.json()).lower(), patch_resp.json()

    @parameterized.expand(
        [
            ("last_n_days_missing_start", {"mode": "last_n_days"}, "start_days_ago"),
            ("range_missing_end", {"mode": "days_ago_range", "start_days_ago": 10}, "end_days_ago"),
            (
                "range_end_not_before_start",
                {"mode": "days_ago_range", "start_days_ago": 3, "end_days_ago": 5},
                "end_days_ago",
            ),
            ("start_out_of_bounds", {"mode": "last_n_days", "start_days_ago": 400}, "start_days_ago"),
            ("unknown_mode", {"mode": "calendar_week"}, "mode"),
        ]
    )
    def test_invalid_ai_window_config_is_rejected(
        self, mock_is_cloud, mock_flag, mock_sync, _name, window, expected_error_field
    ):
        self._enable_ai()
        self._mock_temporal(mock_sync)
        response = self.client.post(
            f"/api/projects/{self.team.id}/subscriptions",
            self._make_ai_payload(ai_prompt_config={"window": window}),
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        assert expected_error_field in str(response.json()), response.json()

    def test_ai_window_round_trips_and_mode_switch_clears_day_bounds(self, mock_is_cloud, mock_flag, mock_sync):
        # Stale day bounds surviving a switch back to since_last_sent would silently pin the window
        # to old day values if the row is ever read without mode dispatch.
        self._enable_ai()
        self._mock_temporal(mock_sync)
        create_resp = self.client.post(
            f"/api/projects/{self.team.id}/subscriptions",
            self._make_ai_payload(ai_prompt_config={"window": {"mode": "last_n_days", "start_days_ago": 14}}),
        )
        assert create_resp.status_code == status.HTTP_201_CREATED, create_resp.json()
        created = create_resp.json()
        assert created["ai_prompt_config"]["window"]["mode"] == "last_n_days"
        assert created["ai_prompt_config"]["window"]["start_days_ago"] == 14

        patch_resp = self.client.patch(
            f"/api/projects/{self.team.id}/subscriptions/{created['id']}",
            {"ai_prompt_config": {"window": {"mode": "since_last_sent"}}},
        )
        assert patch_resp.status_code == status.HTTP_200_OK, patch_resp.json()
        window = patch_resp.json()["ai_prompt_config"]["window"]
        assert window["mode"] == "since_last_sent"
        assert window["start_days_ago"] is None

    def test_garbage_ai_prompt_config_still_serializes_on_read(self, mock_is_cloud, mock_flag, mock_sync):
        # The read path routes through the fail-soft normalizer; without it, DRF's
        # IntegerField.to_representation (int(value)) 500s the detail GET and the team's whole
        # subscription list on an out-of-band row. Guards against removing the override.
        self._enable_ai()
        self._mock_temporal(mock_sync)
        create_resp = self.client.post(f"/api/projects/{self.team.id}/subscriptions", self._make_ai_payload())
        sub_id = create_resp.json()["id"]
        Subscription.objects.filter(pk=sub_id).update(
            ai_prompt_config={"window": {"mode": "bogus", "start_days_ago": "seven", "end_days_ago": True}}
        )

        response = self.client.get(f"/api/projects/{self.team.id}/subscriptions/{sub_id}")

        assert response.status_code == status.HTTP_200_OK, response.json()
        assert response.json()["ai_prompt_config"]["window"] == {
            "mode": "since_last_sent",
            "start_days_ago": None,
            "end_days_ago": None,
        }

    def test_ai_prompt_config_rejected_on_insight_subscription(self, mock_is_cloud, mock_flag, mock_sync):
        self._mock_temporal(mock_sync)
        payload = self._insight_payload()
        payload["ai_prompt_config"] = {"window": {"mode": "last_n_days", "start_days_ago": 7}}
        response = self.client.post(f"/api/projects/{self.team.id}/subscriptions", payload)
        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        assert "ai_prompt_config" in str(response.json()), response.json()

    def test_ai_delivery_display_flags_round_trip_independently(self, mock_is_cloud, mock_flag, mock_sync):
        self._enable_ai()
        self._mock_temporal(mock_sync)
        display_flags = {
            "include_images": True,
            "include_feedback": False,
            "include_manage_link": True,
            "include_posthog_hint": False,
        }

        response = self.client.post(
            f"/api/projects/{self.team.id}/subscriptions",
            self._make_ai_payload(delivery_config=display_flags),
        )

        assert response.status_code == status.HTTP_201_CREATED, response.json()
        expected_config = {"post_all_insights_in_main_message": False, **display_flags}
        assert response.json()["delivery_config"] == expected_config
        subscription = Subscription.objects.get(id=response.json()["id"])
        assert subscription.delivery_config == expected_config

    @parameterized.expand(
        [
            ("changed_flag", False, 1),
            ("unchanged_flag", True, 0),
        ]
    )
    def test_patch_merges_ai_delivery_display_flags(
        self, mock_is_cloud, mock_flag, mock_sync, _name, include_images, expected_redelivery_count
    ):
        self._enable_ai()
        mock_client = self._mock_temporal(mock_sync)
        display_flags = {
            "include_images": True,
            "include_feedback": False,
            "include_manage_link": False,
            "include_posthog_hint": False,
        }
        create_response = self.client.post(
            f"/api/projects/{self.team.id}/subscriptions",
            self._make_ai_payload(delivery_config=display_flags),
        )
        assert create_response.status_code == status.HTTP_201_CREATED, create_response.json()
        mock_client.start_workflow.reset_mock()

        patch_response = self.client.patch(
            f"/api/projects/{self.team.id}/subscriptions/{create_response.json()['id']}",
            {"delivery_config": {"include_images": include_images}},
        )

        assert patch_response.status_code == status.HTTP_200_OK, patch_response.json()
        expected_config = {
            "post_all_insights_in_main_message": False,
            **display_flags,
            "include_images": include_images,
        }
        assert patch_response.json()["delivery_config"] == expected_config
        subscription = Subscription.objects.get(id=create_response.json()["id"])
        assert subscription.delivery_config == expected_config
        assert mock_client.start_workflow.call_count == expected_redelivery_count

    def test_patch_replaces_malformed_existing_ai_delivery_config(self, mock_is_cloud, mock_flag, mock_sync):
        self._enable_ai()
        self._mock_temporal(mock_sync)
        create_response = self.client.post(
            f"/api/projects/{self.team.id}/subscriptions",
            self._make_ai_payload(),
        )
        assert create_response.status_code == status.HTTP_201_CREATED, create_response.json()
        subscription_id = create_response.json()["id"]
        Subscription.objects.filter(id=subscription_id).update(delivery_config="invalid")

        patch_response = self.client.patch(
            f"/api/projects/{self.team.id}/subscriptions/{subscription_id}",
            {"delivery_config": {"include_images": False}},
        )

        assert patch_response.status_code == status.HTTP_200_OK, patch_response.json()
        expected_config = {"include_images": False}
        assert patch_response.json()["delivery_config"] == expected_config
        assert Subscription.objects.get(id=subscription_id).delivery_config == expected_config

    @parameterized.expand(
        [
            ("slack_without_files_write", "slack", "C1234|#general", status.HTTP_201_CREATED, None),
            (
                "email",
                "email",
                "ai@posthog.com",
                status.HTTP_400_BAD_REQUEST,
                "post_all_insights_in_main_message only applies to Slack subscriptions. "
                "This subscription delivers to email, so remove it from delivery_config.",
            ),
        ]
    )
    def test_gallery_option_on_prompt_create(
        self, mock_is_cloud, mock_flag, mock_sync, _name, target_type, target_value, expected_status, expected_detail
    ):
        self._enable_ai()
        self._mock_temporal(mock_sync)
        overrides: dict = {"target_type": target_type, "target_value": target_value}
        if target_type == "slack":
            overrides["integration_id"] = Integration.objects.create(
                team=self.team, kind="slack", config={"scope": "chat:write"}
            ).id

        response = self.client.post(
            f"/api/projects/{self.team.id}/subscriptions",
            self._make_ai_payload(delivery_config={"post_all_insights_in_main_message": True}, **overrides),
        )

        assert response.status_code == expected_status, response.json()
        if expected_detail:
            assert response.json()["detail"] == expected_detail
        else:
            subscription = Subscription.objects.get(id=response.json()["id"])
            assert subscription.delivery_config["post_all_insights_in_main_message"] is True

    def test_gallery_option_is_accepted_on_prompt_patch_without_files_write(self, mock_is_cloud, mock_flag, mock_sync):
        self._enable_ai()
        self._mock_temporal(mock_sync)
        integration = Integration.objects.create(team=self.team, kind="slack", config={"scope": "chat:write"})
        create_response = self.client.post(
            f"/api/projects/{self.team.id}/subscriptions",
            self._make_ai_payload(
                target_type="slack",
                target_value="C1234|#general",
                integration_id=integration.id,
            ),
        )
        assert create_response.status_code == status.HTTP_201_CREATED, create_response.json()
        subscription_id = create_response.json()["id"]

        patch_response = self.client.patch(
            f"/api/projects/{self.team.id}/subscriptions/{subscription_id}",
            {"delivery_config": {"post_all_insights_in_main_message": True}},
        )

        assert patch_response.status_code == status.HTTP_200_OK, patch_response.json()
        subscription = Subscription.objects.get(id=subscription_id)
        assert subscription.delivery_config["post_all_insights_in_main_message"] is True

    def test_gallery_option_is_accepted_as_false_on_a_prompt_subscription(self, mock_is_cloud, mock_flag, mock_sync):
        self._enable_ai()
        self._mock_temporal(mock_sync)

        response = self.client.post(
            f"/api/projects/{self.team.id}/subscriptions",
            self._make_ai_payload(delivery_config={"post_all_insights_in_main_message": False}),
        )

        assert response.status_code == status.HTTP_201_CREATED, response.json()

    @parameterized.expand(
        [
            (
                "single",
                {"include_images": False},
                "include_images only applies to prompt subscriptions. This subscription has "
                "resource_type 'insight', so remove it from delivery_config.",
            ),
            (
                "several",
                {"include_images": False, "include_feedback": True},
                "include_feedback and include_images only apply to prompt subscriptions. This "
                "subscription has resource_type 'insight', so remove them from delivery_config.",
            ),
            (
                "alongside_a_valid_option",
                {"include_manage_link": True, "post_all_insights_in_main_message": False},
                "include_manage_link only applies to prompt subscriptions. This subscription has "
                "resource_type 'insight', so remove it from delivery_config.",
            ),
        ]
    )
    def test_ai_delivery_display_flags_are_rejected_for_insight_subscriptions(
        self, mock_is_cloud, mock_flag, mock_sync, _name, delivery_config, expected_detail
    ):
        self._mock_temporal(mock_sync)
        payload = self._insight_payload()
        payload["delivery_config"] = delivery_config

        response = self.client.post(f"/api/projects/{self.team.id}/subscriptions", payload)

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        # The valid option in the same delivery_config must not be named as the offender.
        assert response.json()["detail"] == expected_detail


class TestSubscriptionObjectAccessControl(APILicensedTest):
    def setUp(self):
        super().setUp()
        self._sync_connect_patcher = patch("products.subscriptions.backend.logic.subscription_writes.sync_connect")
        self.mock_temporal_client = MagicMock(start_workflow=AsyncMock())
        self._sync_connect_patcher.start().return_value = self.mock_temporal_client
        self.addCleanup(self._sync_connect_patcher.stop)
        self.organization.available_product_features = [
            {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL}
        ]
        self.organization.save(update_fields=["available_product_features"])
        self.organization_membership.level = OrganizationMembership.Level.MEMBER
        self.organization_membership.save(update_fields=["level"])

        self.open_insight = Insight.objects.create(team=self.team, filters={"events": [{"id": "$pageview"}]})
        self.restricted_insight = Insight.objects.create(team=self.team, filters={"events": [{"id": "$pageview"}]})
        self.restricted_dashboard = Dashboard.objects.create(team=self.team, name="Private numbers")
        DashboardTile.objects.create(dashboard=self.restricted_dashboard, insight=self.open_insight)
        self._rule("insight", obj=self.restricted_insight)
        self._rule("dashboard", obj=self.restricted_dashboard)

    def _payload(self, **overrides):
        payload = {
            "target_type": "email",
            "target_value": "attacker@example.com",
            "frequency": "daily",
            "interval": 1,
            "start_date": "2022-01-01T00:00:00Z",
            "title": "Exfil",
        }
        payload.update(overrides)
        return payload

    def _subscription_for(self, **kwargs) -> Subscription:
        return create_subscription(team=self.team, created_by=self.user, **kwargs)

    def _delivery_for(self, subscription: Subscription, **overrides) -> SubscriptionDelivery:
        return SubscriptionDelivery.objects.create(
            subscription=subscription,
            team=self.team,
            temporal_workflow_id=f"wf-{subscription.id}",
            idempotency_key=f"key-{subscription.id}",
            trigger_type="scheduled",
            target_type="email",
            target_value="owner@example.com",
            status=SubscriptionDelivery.Status.COMPLETED,
            **{
                "content_snapshot": {
                    "insights": [{"id": self.open_insight.id, "name": "Secret", "query_results": [[1, 2, 3]]}]
                },
                **overrides,
            },
        )

    def _rule(self, resource: str, *, obj=None, level: str = "none", for_member: bool = True, team=None) -> None:
        AccessControl.objects.create(
            team=team or self.team,
            resource=resource,
            resource_id=str(obj.id) if obj is not None else None,
            organization_member=self.organization_membership if for_member else None,
            access_level=level,
        )
        cache.clear()

    def _dashboard_with_tiles(self, *insights: Insight) -> Dashboard:
        dashboard = Dashboard.objects.create(team=self.team, name="Team dashboard")
        for insight in insights:
            DashboardTile.objects.create(dashboard=dashboard, insight=insight)
        return dashboard

    def test_rejects_context_dashboard_with_an_unreadable_tile(self):
        self.organization.is_ai_data_processing_approved = True
        self.organization.save(update_fields=["is_ai_data_processing_approved"])
        dashboard = self._dashboard_with_tiles(self.open_insight, self.restricted_insight)

        with (
            patch("products.subscriptions.backend.logic.subscription_writes.is_cloud", return_value=True),
            patch(
                "products.subscriptions.backend.logic.subscription_writes.posthoganalytics.feature_enabled",
                return_value=True,
            ),
        ):
            response = self.client.post(
                f"/api/projects/{self.team.id}/subscriptions",
                self._payload(
                    prompt="Summarize the dashboard",
                    contexts=[{"dashboard_id": dashboard.id}],
                    send_test_now=False,
                ),
            )

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        assert response.json()["attr"] == "contexts"
        assert not Subscription.objects.filter(team_id=self.team.id, prompt="Summarize the dashboard").exists()

    def _sub_on_an_open_insight(self) -> Subscription:
        return self._subscription_for(insight=self.open_insight)

    def _sub_on_a_restricted_insight(self) -> Subscription:
        return self._subscription_for(insight=self.restricted_insight)

    def _sub_on_a_restricted_dashboard(self) -> Subscription:
        return self._subscription_for(dashboard=self.restricted_dashboard)

    def _sub_on_an_ai_prompt(self) -> Subscription:
        return self._subscription_for(prompt="How did signups do last week?")

    def _ai_sub_with_contexts(self, *targets: Insight | Dashboard) -> Subscription:
        subscription = self._sub_on_an_ai_prompt()
        for target in targets:
            context_kwargs = {"insight": target} if isinstance(target, Insight) else {"dashboard": target}
            SubscriptionContext.objects.for_team(self.team.id).create(
                team_id=self.team.id,
                subscription=subscription,
                **context_kwargs,
            )
        return subscription

    @staticmethod
    def _rename_context_target(target: Insight | Dashboard, name: str) -> None:
        if isinstance(target, Insight):
            Insight.objects.filter(pk=target.pk).update(name=name)
        else:
            Dashboard.objects.filter(pk=target.pk).update(name=name)
        target.name = name

    def _sub_exporting_an_insight_restricted_afterwards(self) -> Subscription:
        exported = Insight.objects.create(team=self.team, filters={"events": [{"id": "$pageview"}]})
        subscription = self._subscription_for(dashboard=self._dashboard_with_tiles(exported))
        subscription.dashboard_export_insights.set([exported])
        self._rule("insight", obj=exported)
        return subscription

    def _sub_rendering_every_tile(self) -> Subscription:
        return self._subscription_for(dashboard=self._dashboard_with_tiles(self.open_insight, self.restricted_insight))

    def _sub_selecting_only_the_open_tile(self) -> Subscription:
        subscription = self._subscription_for(
            dashboard=self._dashboard_with_tiles(self.open_insight, self.restricted_insight)
        )
        subscription.dashboard_export_insights.set([self.open_insight])
        return subscription

    def _sub_whose_restricted_tile_was_removed(self) -> Subscription:
        dashboard = self._dashboard_with_tiles(self.open_insight)
        restricted_tile = DashboardTile.objects.create(dashboard=dashboard, insight=self.restricted_insight)
        subscription = self._subscription_for(dashboard=dashboard)
        restricted_tile.deleted = True
        restricted_tile.save(update_fields=["deleted"])
        return subscription

    def _sub_under_a_resource_wide_deny(self) -> Subscription:
        self._rule("insight")
        return self._subscription_for(insight=self.open_insight)

    def _sub_under_a_dashboard_resource_wide_deny(self) -> Subscription:
        self._rule("dashboard")
        return self._subscription_for(dashboard=self._dashboard_with_tiles(self.open_insight))

    def _sub_under_a_lone_resource_wide_deny(self) -> Subscription:
        AccessControl.objects.filter(team=self.team).delete()
        return self._sub_under_a_resource_wide_deny()

    def _sub_under_a_resource_wide_deny_with_a_grant(self) -> Subscription:
        self._rule("insight")
        self._rule("insight", obj=self.open_insight, level="viewer")
        return self._subscription_for(insight=self.open_insight)

    def _sub_read_by_an_org_admin(self) -> Subscription:
        self.organization_membership.level = OrganizationMembership.Level.ADMIN
        self.organization_membership.save(update_fields=["level"])
        private_insight = Insight.objects.create(team=self.team, filters={"events": [{"id": "$pageview"}]})
        self._rule("insight", obj=private_insight, for_member=False)
        return self._subscription_for(insight=private_insight)

    def _sub_in_a_team_without_rules(self) -> Subscription:
        AccessControl.objects.filter(team=self.team).delete()
        cache.clear()
        return self._subscription_for(insight=self.open_insight)

    def _sub_on_a_soft_deleted_restricted_insight(self) -> Subscription:
        subscription = self._subscription_for(insight=self.restricted_insight)
        self.restricted_insight.deleted = True
        self.restricted_insight.save(update_fields=["deleted"])
        return subscription

    def _sub_on_a_soft_deleted_restricted_dashboard(self) -> Subscription:
        subscription = self._subscription_for(dashboard=self.restricted_dashboard)
        self.restricted_dashboard.deleted = True
        self.restricted_dashboard.save(update_fields=["deleted"])
        return subscription

    def _delivery_rendering_a_restricted_dashboard_after_the_read(self, viewer: UserAccessControl) -> bool:
        subscription = self._sub_on_an_open_insight()
        visible = viewable_deliveries(
            SubscriptionDelivery.objects.filter(subscription=subscription), viewer, self.team.id
        )
        late = self._delivery_for(
            subscription, content_snapshot={"dashboard": {"id": self.restricted_dashboard.id}, "insights": []}
        )
        return visible.filter(pk=late.pk).exists()

    def _subscription_repointed_at_a_restricted_dashboard_after_the_read(self, viewer: UserAccessControl) -> bool:
        subscription = self._sub_on_an_open_insight()
        visible = viewable_subscriptions(Subscription.objects.filter(pk=subscription.pk), viewer, self.team.id)
        Subscription.objects.filter(pk=subscription.pk).update(insight=None, dashboard=self.restricted_dashboard)
        return visible.exists()

    def _context_on_a_restricted_dashboard_added_after_the_read(self, viewer: UserAccessControl) -> bool:
        subscription = self._sub_on_an_ai_prompt()
        visible = viewable_subscriptions(Subscription.objects.filter(pk=subscription.pk), viewer, self.team.id)
        SubscriptionContext.objects.for_team(self.team.id).create(
            team_id=self.team.id, subscription=subscription, dashboard=self.restricted_dashboard
        )
        return visible.exists()

    @parameterized.expand(
        [
            (
                "a delivery that renders a restricted dashboard",
                "_delivery_rendering_a_restricted_dashboard_after_the_read",
            ),
            (
                "a subscription repointed at a restricted dashboard",
                "_subscription_repointed_at_a_restricted_dashboard_after_the_read",
            ),
            ("a context on a restricted dashboard", "_context_on_a_restricted_dashboard_added_after_the_read"),
        ]
    )
    def test_a_row_written_between_the_dashboard_read_and_the_filter_stays_hidden(self, _name, write_after_the_read):
        viewer = UserAccessControl(user=self.user, team=self.team)

        assert getattr(self, write_after_the_read)(viewer) is False

    def _assert_visibility(self, subscription: Subscription, *, sees_subscription: bool, sees_deliveries: bool) -> None:
        listed = self.client.get(f"/api/projects/{self.team.id}/subscriptions")
        assert listed.status_code == status.HTTP_200_OK
        assert [row["id"] for row in listed.json()["results"]] == ([subscription.id] if sees_subscription else [])

        retrieved = self.client.get(f"/api/projects/{self.team.id}/subscriptions/{subscription.id}")
        expected = status.HTTP_200_OK if sees_subscription else status.HTTP_403_FORBIDDEN
        assert retrieved.status_code == expected, retrieved.json()

        deliveries = self.client.get(f"/api/environments/{self.team.id}/subscriptions/{subscription.id}/deliveries/")
        assert deliveries.status_code == status.HTTP_200_OK
        assert len(deliveries.json()["results"]) == (1 if sees_deliveries else 0)

    @parameterized.expand(
        [
            ("an open insight", "_sub_on_an_open_insight", True, True),
            ("an AI prompt, so no target at all", "_sub_on_an_ai_prompt", True, True),
            ("a restricted insight", "_sub_on_a_restricted_insight", False, False),
            ("a restricted dashboard", "_sub_on_a_restricted_dashboard", False, False),
            (
                "an exported insight restricted after saving",
                "_sub_exporting_an_insight_restricted_afterwards",
                False,
                False,
            ),
            ("no selection and a restricted tile", "_sub_rendering_every_tile", False, False),
            ("a selection that leaves the restricted tile out", "_sub_selecting_only_the_open_tile", True, True),
            ("a restricted tile that was removed", "_sub_whose_restricted_tile_was_removed", True, False),
            ("a deny on the whole insight resource", "_sub_under_a_resource_wide_deny", False, False),
            ("a deny on the whole dashboard resource", "_sub_under_a_dashboard_resource_wide_deny", False, False),
            ("that deny as the only rule in the team", "_sub_under_a_lone_resource_wide_deny", False, False),
            ("that deny with the insight granted back", "_sub_under_a_resource_wide_deny_with_a_grant", True, True),
            ("an org admin reading a private insight", "_sub_read_by_an_org_admin", True, True),
            ("a team with no access rules", "_sub_in_a_team_without_rules", True, True),
            ("a restricted insight that was soft-deleted", "_sub_on_a_soft_deleted_restricted_insight", True, False),
            (
                "a restricted dashboard that was soft-deleted",
                "_sub_on_a_soft_deleted_restricted_dashboard",
                True,
                False,
            ),
        ]
    )
    def test_target_access_decides_what_the_caller_sees(self, _name, builder, sees_subscription, sees_deliveries):
        subscription = getattr(self, builder)()
        self._delivery_for(subscription)

        self._assert_visibility(subscription, sees_subscription=sees_subscription, sees_deliveries=sees_deliveries)

    def test_summaries_require_viewer_access_to_the_source(self):
        self._delivery_for(self._sub_on_a_restricted_dashboard(), change_summary="Private summary")

        response = self.client.get(
            f"/api/projects/{self.team.id}/subscriptions/summaries/", {"dashboard": self.restricted_dashboard.id}
        )

        assert response.status_code == status.HTTP_403_FORBIDDEN, response.json()

    def test_summaries_hide_a_dashboard_delivery_that_renders_a_restricted_tile(self):
        dashboard = self._dashboard_with_tiles(self.open_insight, self.restricted_insight)
        self._delivery_for(
            self._subscription_for(dashboard=dashboard),
            change_summary="Covers a private tile",
            content_snapshot={"dashboard": {"id": dashboard.id}, "insights": []},
        )

        response = self.client.get(
            f"/api/projects/{self.team.id}/subscriptions/summaries/", {"dashboard": dashboard.id}
        )

        assert response.status_code == status.HTTP_200_OK, response.json()
        assert response.json()["results"] == []

    @parameterized.expand(
        [
            ("restricted insight", "restricted_insight"),
            ("restricted dashboard", "restricted_dashboard"),
        ]
    )
    def test_ai_subscription_with_any_unreadable_live_context_is_hidden(self, _name, target_attribute):
        subscription = self._ai_sub_with_contexts(self.open_insight, getattr(self, target_attribute))

        listed = self.client.get(f"/api/projects/{self.team.id}/subscriptions")
        retrieved = self.client.get(f"/api/projects/{self.team.id}/subscriptions/{subscription.id}")

        assert listed.status_code == status.HTTP_200_OK, listed.json()
        assert subscription.id not in [row["id"] for row in listed.json()["results"]]
        assert retrieved.status_code == status.HTTP_403_FORBIDDEN, retrieved.json()

    def test_ai_subscription_with_a_context_dashboard_containing_an_unreadable_tile_is_hidden(self):
        dashboard = self._dashboard_with_tiles(self.open_insight, self.restricted_insight)
        subscription = self._ai_sub_with_contexts(dashboard)
        self._delivery_for(subscription)

        self._assert_visibility(subscription, sees_subscription=False, sees_deliveries=False)

    @parameterized.expand(
        [
            ("restricted insight", lambda self: self.restricted_insight),
            ("restricted dashboard", lambda self: self.restricted_dashboard),
            (
                "dashboard with a restricted tile",
                lambda self: self._dashboard_with_tiles(self.open_insight, self.restricted_insight),
            ),
        ]
    )
    def test_historical_delivery_keeps_context_authorization_after_contexts_are_cleared(self, _name, target_factory):
        target = target_factory(self)
        kind = "insight" if isinstance(target, Insight) else "dashboard"
        subscription = self._ai_sub_with_contexts(target)
        self._delivery_for(subscription, context_refs=[f"{kind}:{target.id}"])
        SubscriptionContext.objects.for_team(self.team.id).filter(subscription=subscription).delete()

        self._assert_visibility(subscription, sees_subscription=True, sees_deliveries=False)

    @parameterized.expand(
        [
            ("a restricted insight", lambda self: {"insights": [{"id": self.restricted_insight.id}]}),
            (
                "a restricted dashboard",
                lambda self: {
                    "dashboard": {"id": self.restricted_dashboard.id},
                    "insights": [{"id": self.open_insight.id}],
                },
            ),
            (
                "a restricted tile on an open dashboard",
                lambda self: {
                    "dashboard": {"id": self._dashboard_with_tiles(self.open_insight).id},
                    "insights": [{"id": self.open_insight.id}, {"id": self.restricted_insight.id}],
                },
            ),
        ]
    )
    def test_historical_delivery_keeps_the_authorization_of_what_it_rendered_after_the_target_changes(
        self, _name, rendered_snapshot
    ):
        subscription = self._sub_on_an_open_insight()
        self._delivery_for(subscription, content_snapshot=rendered_snapshot(self))

        self._assert_visibility(subscription, sees_subscription=True, sees_deliveries=False)

    @parameterized.expand(
        [
            ("restricted insight", "restricted_insight"),
            ("restricted dashboard", "restricted_dashboard"),
        ]
    )
    def test_unsnapshotted_delivery_falls_back_to_unreadable_live_context(self, _name, target_attribute):
        target = getattr(self, target_attribute)
        secret_name = f"Private context {uuid4()}"
        self._rename_context_target(target, secret_name)
        subscription = self._sub_on_an_ai_prompt()
        delivery = self._delivery_for(subscription)
        context_kwargs = {"insight": target} if isinstance(target, Insight) else {"dashboard": target}
        SubscriptionContext.objects.for_team(self.team.id).create(
            team_id=self.team.id,
            subscription=subscription,
            **context_kwargs,
        )

        response = self.client.get(f"/api/environments/{self.team.id}/subscriptions/{subscription.id}/deliveries/")

        assert response.status_code == status.HTTP_200_OK, response.json()
        assert response.json()["results"] == []
        assert str(delivery.id) not in response.content.decode()
        assert str(target.id) not in response.content.decode()
        assert secret_name not in response.content.decode()

    @parameterized.expand(
        [
            ("restricted insight", "restricted_insight"),
            ("restricted dashboard", "restricted_dashboard"),
        ]
    )
    def test_delivery_detail_forbids_ai_subscription_with_unreadable_context(self, _name, target_attribute):
        target = getattr(self, target_attribute)
        secret_name = f"Private context {uuid4()}"
        self._rename_context_target(target, secret_name)
        subscription = self._ai_sub_with_contexts(target)
        delivery = self._delivery_for(subscription)

        response = self.client.get(
            f"/api/environments/{self.team.id}/subscriptions/{subscription.id}/deliveries/{delivery.id}/"
        )

        assert response.status_code == status.HTTP_404_NOT_FOUND, response.json()
        assert str(delivery.id) not in response.content.decode()
        assert str(target.id) not in response.content.decode()
        assert secret_name not in response.content.decode()

    @parameterized.expand(
        [
            ("restricted insight", "restricted_insight", "insight_id"),
            ("restricted dashboard", "restricted_dashboard", "dashboard_id"),
        ]
    )
    def test_cannot_add_an_unreadable_context(self, _name, target_attribute, identifier):
        subscription = self._sub_on_an_ai_prompt()
        target = getattr(self, target_attribute)

        response = self.client.patch(
            f"/api/projects/{self.team.id}/subscriptions/{subscription.id}",
            {"contexts": [{identifier: target.id}], "send_test_now": False},
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        assert response.json()["attr"] == "contexts"
        assert "Viewer access" in response.json()["detail"]

    def _create_on_a_restricted_insight(self):
        return self.client.post(
            f"/api/projects/{self.team.id}/subscriptions", self._payload(insight=self.restricted_insight.id)
        )

    @parameterized.expand(
        [
            (restricted, kind)
            for restricted in (False, True)
            for kind in ("selection", "insight_context", "dashboard_context")
        ]
    )
    def test_transfer_checks_the_new_owners_content(self, restricted_content: bool, kind: str) -> None:
        admin = User.objects.create_user(email="admin@example.com", first_name="Admin", password=None)
        OrganizationMembership.objects.create(
            organization=self.organization, user=admin, level=OrganizationMembership.Level.ADMIN
        )
        selected_insight = self.restricted_insight if restricted_content else self.open_insight
        if kind == "selection":
            dashboard = self._dashboard_with_tiles(self.open_insight, self.restricted_insight)
            subscription = create_subscription(team=self.team, created_by=admin, dashboard=dashboard, enabled=False)
            subscription.dashboard_export_insights.set([selected_insight])
        else:
            context = selected_insight if kind == "insight_context" else self._dashboard_with_tiles(selected_insight)
            subscription = self._ai_sub_with_contexts(context)
            subscription.created_by = admin
            subscription.enabled = False
            subscription.save()
        self.client.force_login(admin)

        response = self.client.post(
            f"/api/projects/{self.team.id}/subscriptions/{subscription.id}/take_ownership/",
            {"user_uuid": str(self.user.uuid)},
        )

        subscription.refresh_from_db()
        if kind == "selection":
            assert list(subscription.dashboard_export_insights.values_list("id", flat=True)) == [selected_insight.id]
        if restricted_content:
            assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
            assert "access" in response.json()["detail"]
            assert subscription.created_by == admin
            assert subscription.enabled is False
            assert not ActivityLog.objects.filter(
                scope="Subscription",
                item_id=str(subscription.id),
                activity__in=["took_ownership", "transferred_ownership"],
            ).exists()
        else:
            assert response.status_code == status.HTTP_200_OK, response.content
            assert subscription.created_by == self.user
            assert subscription.enabled is True
            self.client.force_login(self.user)
            assert self.client.get(f"/api/projects/{self.team.id}/subscriptions/{subscription.id}/").status_code == 200

    def test_transfer_rejects_an_ai_owner_without_query_access(self) -> None:
        admin = User.objects.create_user(email="admin@example.com", first_name="Admin", password=None)
        OrganizationMembership.objects.create(
            organization=self.organization, user=admin, level=OrganizationMembership.Level.ADMIN
        )
        subscription = self._sub_on_an_ai_prompt()
        subscription.created_by = admin
        subscription.enabled = False
        subscription.save()
        self._rule("query")
        self.client.force_login(admin)

        response = self.client.post(
            f"/api/projects/{self.team.id}/subscriptions/{subscription.id}/take_ownership/",
            {"user_uuid": str(self.user.uuid)},
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
        assert response.json()["detail"] == "The new owner needs query access for AI prompt subscriptions."
        subscription.refresh_from_db()
        assert subscription.created_by == admin
        assert subscription.enabled is False
        assert not ActivityLog.objects.filter(
            scope="Subscription", item_id=str(subscription.id), activity__in=["took_ownership", "transferred_ownership"]
        ).exists()

    def _create_on_a_restricted_dashboard(self):
        return self.client.post(
            f"/api/projects/{self.team.id}/subscriptions",
            self._payload(dashboard=self.restricted_dashboard.id, dashboard_export_insights=[self.open_insight.id]),
        )

    def _create_selecting_a_restricted_insight(self):
        dashboard = self._dashboard_with_tiles(self.open_insight, self.restricted_insight)
        return self.client.post(
            f"/api/projects/{self.team.id}/subscriptions",
            self._payload(
                dashboard=dashboard.id,
                dashboard_export_insights=[self.open_insight.id, self.restricted_insight.id],
            ),
        )

    def _patch_adding_a_restricted_insight(self):
        subscription = self._sub_selecting_only_the_open_tile()
        return self.client.patch(
            f"/api/projects/{self.team.id}/subscriptions/{subscription.id}",
            {"dashboard_export_insights": [self.open_insight.id, self.restricted_insight.id]},
        )

    def _create_selecting_an_insight_from_another_team(self):
        other_team = Team.objects.create(organization=self.organization, name="Other team")
        foreign_insight = Insight.objects.create(team=other_team, filters={"events": [{"id": "$pageview"}]})
        dashboard = self._dashboard_with_tiles(self.restricted_insight)
        return self.client.post(
            f"/api/projects/{self.team.id}/subscriptions",
            self._payload(
                dashboard=dashboard.id,
                dashboard_export_insights=[foreign_insight.id, self.restricted_insight.id],
            ),
        )

    @parameterized.expand(
        [
            ("the insight target", "_create_on_a_restricted_insight", "insight", "Viewer access"),
            ("the dashboard target", "_create_on_a_restricted_dashboard", "dashboard", "Viewer access"),
            (
                "an insight in the export selection",
                "_create_selecting_a_restricted_insight",
                "dashboard_export_insights",
                "Viewer access",
            ),
            (
                "an insight a PATCH adds to the selection",
                "_patch_adding_a_restricted_insight",
                "dashboard_export_insights",
                "Viewer access",
            ),
            (
                "an insight from another team, which outranks the access error",
                "_create_selecting_an_insight_from_another_team",
                "dashboard_export_insights",
                "not in your team",
            ),
        ]
    )
    def test_write_is_rejected_when_the_caller_cannot_view_a_target(self, _name, request_builder, attr, message):
        response = getattr(self, request_builder)()

        body = response.json()
        assert response.status_code == status.HTTP_400_BAD_REQUEST, body
        assert body["attr"] == attr, body
        assert message in body["detail"], body
        self.mock_temporal_client.start_workflow.assert_not_called()

    def test_create_allows_an_open_insight(self):
        response = self.client.post(
            f"/api/projects/{self.team.id}/subscriptions", self._payload(insight=self.open_insight.id)
        )

        assert response.status_code == status.HTTP_201_CREATED, response.json()

    @parameterized.expand(
        [
            ("patch", "patch", "", {"target_value": "attacker@example.com"}),
            ("test_delivery", "post", "/test-delivery", None),
        ]
    )
    def test_restricted_subscription_cannot_be_written_by_id(self, _name, method, url_suffix, body):
        subscription = self._sub_on_a_restricted_insight()

        url = f"/api/projects/{self.team.id}/subscriptions/{subscription.id}{url_suffix}"
        response = getattr(self.client, method)(url, body)

        assert response.status_code == status.HTTP_403_FORBIDDEN, response.json()

    def test_insight_filter_does_not_confirm_a_restricted_subscription(self):
        hidden = self._sub_on_a_restricted_insight()

        filtered = self.client.get(f"/api/projects/{self.team.id}/subscriptions?insight={self.restricted_insight.id}")

        assert filtered.status_code == status.HTTP_200_OK
        assert filtered.json()["results"] == []
        assert Subscription.objects.filter(pk=hidden.pk).exists()

    def test_tile_rule_holds_for_a_dashboard_read_through_an_environment(self):
        environment = Team.objects.create(organization=self.organization, parent_team=self.team, name="Environment")
        self._rule("insight", obj=self.restricted_insight, team=environment)
        dashboard = Dashboard.objects.create(team=environment, name="Team dashboard")
        DashboardTile.objects.create(dashboard=dashboard, insight=self.open_insight)
        DashboardTile.objects.create(dashboard=dashboard, insight=self.restricted_insight)
        subscription = create_subscription(team=environment, created_by=self.user, dashboard=dashboard)

        listed = self.client.get(f"/api/environments/{environment.id}/subscriptions")

        assert listed.status_code == status.HTTP_200_OK
        assert subscription.id not in [row["id"] for row in listed.json()["results"]]

    def test_multi_insight_dashboard_subscription_is_returned_exactly_once(self):
        second_insight = Insight.objects.create(team=self.team, filters={"events": [{"id": "$pageview"}]})
        subscription = self._subscription_for(dashboard=self._dashboard_with_tiles(self.open_insight, second_insight))
        subscription.dashboard_export_insights.set([self.open_insight, second_insight])
        self._delivery_for(subscription)

        self._assert_visibility(subscription, sees_subscription=True, sees_deliveries=True)

    @parameterized.expand(
        [
            ("a rename", {"title": "Renamed"}, status.HTTP_400_BAD_REQUEST),
            ("a new recipient", {"target_value": "attacker@example.com"}, status.HTTP_400_BAD_REQUEST),
            ("turning it off", {"deleted": True}, status.HTTP_200_OK),
        ]
    )
    def test_write_to_a_soft_deleted_restricted_target_may_only_turn_it_off(self, _name, body, expected):
        subscription = self._subscription_for(insight=self.restricted_insight)
        self.restricted_insight.deleted = True
        self.restricted_insight.save(update_fields=["deleted"])

        response = self.client.patch(f"/api/projects/{self.team.id}/subscriptions/{subscription.id}", body)

        assert response.status_code == expected, response.json()

    @parameterized.expand([("an open insight", False), ("a restricted insight", True)])
    def test_subscription_on_a_soft_deleted_target_can_still_be_turned_off(self, _name, restricted):
        target = self.restricted_insight if restricted else self.open_insight
        subscription = self._subscription_for(insight=target)
        target.deleted = True
        target.save(update_fields=["deleted"])

        response = self.client.patch(f"/api/projects/{self.team.id}/subscriptions/{subscription.id}", {"deleted": True})

        assert response.status_code == status.HTTP_200_OK, response.json()

    @parameterized.expand([("a rename", {"title": "Renamed"}), ("turning it off", {"deleted": True})])
    def test_patch_that_omits_the_selection_is_accepted(self, _name, body):
        subscription = self._sub_selecting_only_the_open_tile()

        response = self.client.patch(f"/api/projects/{self.team.id}/subscriptions/{subscription.id}", body)

        assert response.status_code == status.HTTP_200_OK, response.json()

    def test_repointing_an_empty_selection_at_a_restricted_tile_is_rejected(self):
        subscription = self._subscription_for(dashboard=self._dashboard_with_tiles(self.open_insight))
        target_dashboard = self._dashboard_with_tiles(self.open_insight, self.restricted_insight)

        response = self.client.patch(
            f"/api/projects/{self.team.id}/subscriptions/{subscription.id}",
            {"dashboard": target_dashboard.id, "target_value": "attacker@example.com"},
        )

        body = response.json()
        assert response.status_code == status.HTTP_400_BAD_REQUEST, body
        assert body["attr"] == "dashboard", body
        assert "Viewer access to every insight on this dashboard" in body["detail"], body
        self.mock_temporal_client.start_workflow.assert_not_called()

    def _insight_over_a_governed_view(self) -> Insight:
        DataWarehouseSavedQuery.objects.create(
            team=self.team,
            name="governed_view",
            query={"kind": "HogQLQuery", "query": "SELECT 1 AS id"},
            columns={"id": "String"},
        )
        return Insight.objects.create(
            team=self.team,
            query={
                "kind": "DataTableNode",
                "source": {"kind": "HogQLQuery", "query": "SELECT id FROM governed_view"},
            },
        )

    def _deny_warehouse_tables(self) -> None:
        self._rule("warehouse_objects", for_member=False)

    @parameterized.expand([(False, "owner"), (True, "owner"), (False, None), (True, None)])
    def test_transfer_checks_the_owners_table_access(self, enabled: bool, denied_user: str | None) -> None:
        self.organization_membership.level = OrganizationMembership.Level.ADMIN
        self.organization_membership.save()
        owner = User.objects.create_user(email="new-owner@example.com", first_name="New owner", password=None)
        owner_membership = OrganizationMembership.objects.create(organization=self.organization, user=owner)
        subscription = self._subscription_for(insight=self._insight_over_a_governed_view(), enabled=enabled)
        if denied_user:
            AccessControl.objects.create(
                team=self.team,
                resource="warehouse_objects",
                organization_member=owner_membership,
                access_level="none",
            )

        with patch(WAREHOUSE_ACCESS_CONTROL_FLAG, return_value=True):
            response = self.client.post(
                f"/api/projects/{self.team.id}/subscriptions/{subscription.id}/take_ownership/",
                {"user_uuid": str(owner.uuid)},
            )

        subscription.refresh_from_db()
        if denied_user:
            assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
            assert "the new owner doesn't have access to `governed_view`" in response.json()["detail"]
            assert subscription.created_by == self.user
            assert subscription.enabled is enabled
            assert not ActivityLog.objects.filter(
                scope="Subscription",
                item_id=str(subscription.id),
                activity__in=["took_ownership", "transferred_ownership"],
            ).exists()
        else:
            assert response.status_code == status.HTTP_200_OK, response.content
            assert subscription.created_by == owner
            assert subscription.enabled is True

    def _insight_target(self, insight: Insight) -> dict:
        return {"insight": insight.id}

    def _dashboard_target(self, insight: Insight) -> dict:
        return {"dashboard": self._dashboard_with_tiles(insight).id, "dashboard_export_insights": [insight.id]}

    @parameterized.expand([("an insight", "_insight_target"), ("a dashboard tile", "_dashboard_target")])
    def test_create_is_rejected_when_the_caller_cannot_read_a_delivered_table(self, _name, target_builder):
        insight = self._insight_over_a_governed_view()
        self._deny_warehouse_tables()

        with patch(WAREHOUSE_ACCESS_CONTROL_FLAG, return_value=True):
            response = self.client.post(
                f"/api/projects/{self.team.id}/subscriptions", self._payload(**getattr(self, target_builder)(insight))
            )

        body = response.json()
        assert response.status_code == status.HTTP_400_BAD_REQUEST, body
        assert "Can't save this subscription" in body["detail"], body
        assert "governed_view" in body["detail"], body
        assert not Subscription.objects.filter(team_id=self.team.id).exists()
        self.mock_temporal_client.start_workflow.assert_not_called()

    def test_create_allows_a_member_who_can_read_the_delivered_table(self):
        insight = self._insight_over_a_governed_view()

        with patch(WAREHOUSE_ACCESS_CONTROL_FLAG, return_value=True):
            response = self.client.post(
                f"/api/projects/{self.team.id}/subscriptions", self._payload(insight=insight.id)
            )

        assert response.status_code == status.HTTP_201_CREATED, response.json()

    def test_update_recipients_is_rejected_when_a_selected_tile_is_hidden(self):
        insight = self._insight_over_a_governed_view()
        dashboard = self._dashboard_with_tiles(insight)
        subscription = self._subscription_for(dashboard=dashboard)
        subscription.dashboard_export_insights.add(insight)
        # A hidden tile leaves the delivery; a tile restore brings it back without a subscription write.
        DashboardTile.objects.filter(dashboard=dashboard, insight=insight).update(deleted=True)
        self._deny_warehouse_tables()

        with patch(WAREHOUSE_ACCESS_CONTROL_FLAG, return_value=True):
            response = self.client.patch(
                f"/api/projects/{self.team.id}/subscriptions/{subscription.id}",
                {"target_value": "attacker@example.com"},
            )

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        assert "governed_view" in response.json()["detail"]

    @parameterized.expand(
        [
            ("a new recipient", {}, {"target_value": "attacker@example.com"}, status.HTTP_400_BAD_REQUEST),
            ("turning it off", {}, {"deleted": True}, status.HTTP_200_OK),
            ("disabling it", {}, {"enabled": False}, status.HTTP_200_OK),
            # The recipient change would outlive the disable, so turning it off does not excuse it.
            (
                "disabling it and changing recipients",
                {},
                {"enabled": False, "target_value": "attacker@example.com"},
                status.HTTP_400_BAD_REQUEST,
            ),
            ("restoring it", {"deleted": True}, {"deleted": False}, status.HTTP_400_BAD_REQUEST),
            ("re-enabling it", {"enabled": False}, {"enabled": True}, status.HTTP_400_BAD_REQUEST),
        ]
    )
    def test_update_by_a_caller_denied_a_delivered_table_may_only_turn_it_off(self, _name, state, body, expected):
        subscription = self._subscription_for(insight=self._insight_over_a_governed_view(), **state)
        self._deny_warehouse_tables()

        with patch(WAREHOUSE_ACCESS_CONTROL_FLAG, return_value=True):
            response = self.client.patch(f"/api/projects/{self.team.id}/subscriptions/{subscription.id}", body)

        assert response.status_code == expected, response.json()
        subscription.refresh_from_db()
        assert subscription.target_value == "test1@posthog.com,test2@posthog.com"
