import json
from datetime import UTC, datetime
from typing import Any, Optional

import time_machine
from posthog.test.base import APIBaseTest, ClickhouseTestMixin, QueryMatchingTest
from unittest.mock import ANY, MagicMock, patch

from django.conf import UserSettingsHolder, settings
from django.db import DatabaseError, connection
from django.test.utils import CaptureQueriesContext

import jwt
from parameterized import parameterized
from rest_framework import status

from posthog.models.activity_logging.activity_log import ActivityLog
from posthog.models.integration import Integration

from products.access_control.backend.models.access_control import AccessControl
from products.actions.backend.facade.api import get_actions
from products.actions.backend.facade.testing import create_action
from products.cdp.backend.api.hog_function import (
    MAX_HOG_CODE_SIZE_BYTES,
    MAX_LOG_TRANSFORMATIONS_PER_TEAM,
    MAX_TRANSFORMATIONS_PER_TEAM,
    HogFunctionViewSet,
)
from products.cdp.backend.api.test.test_hog_function_templates import MOCK_NODE_TEMPLATES
from products.cdp.backend.filters import RUNTIME_CONTRACT
from products.cdp.backend.models.hog_function_template import HogFunctionTemplate
from products.cdp.backend.models.hog_functions.hog_function import (
    DEFAULT_STATE,
    MAX_EXECUTION_ORDER,
    HogFunction,
    HogFunctionState,
)
from products.cdp.backend.models.hog_functions.hog_function_revision import HogFunctionRevision
from products.cdp.backend.services.hog_function_content import comparable_content
from products.cdp.backend.templates.fixtures import template_pagerduty, template_slack, template_webhook
from products.cdp.backend.templates.helpers import mock_transpile
from products.cdp.backend.templates.hog_function_template import sync_template_to_db
from products.cdp.backend.test.liquid_validate_fake import (
    BROKEN_LIQUID,
    LIQUID_VALIDATE_KEY,
    broken_liquid_error,
    fake_liquid_validate_api,
)
from products.cohorts.backend.models.cohort import Cohort

from common.hogvm.python.operation import HOGQL_BYTECODE_VERSION, Operation

webhook_template = MOCK_NODE_TEMPLATES[0]
geoip_template = MOCK_NODE_TEMPLATES[2]


EXAMPLE_FULL: dict[str, Any] = {
    "name": "HogHook",
    "hog": "fetch(inputs.url, {\n  'headers': inputs.headers,\n  'body': inputs.payload,\n  'method': inputs.method\n});",
    "type": "destination",
    "code_language": "hog",
    "enabled": True,
    "inputs_schema": [
        {"key": "url", "type": "string", "label": "Webhook URL", "required": True},
        {"key": "payload", "type": "json", "label": "JSON Payload", "required": True},
        {
            "key": "method",
            "type": "choice",
            "label": "HTTP Method",
            "choices": [
                {"label": "POST", "value": "POST"},
                {"label": "PUT", "value": "PUT"},
                {"label": "PATCH", "value": "PATCH"},
                {"label": "GET", "value": "GET"},
            ],
            "required": True,
        },
        {"key": "headers", "type": "dictionary", "label": "Headers", "required": False},
    ],
    "inputs": {
        "url": {
            "value": "http://localhost:2080/0e02d917-563f-4050-9725-aad881b69937",
        },
        "method": {"value": "POST"},
        "headers": {
            "value": {"version": "v={event.properties.$lib_version}"},
        },
        "payload": {
            "value": {
                "event": "{event}",
                "groups": "{groups}",
                "nested": {"foo": "{event.url}"},
                "person": "{person}",
                "event_url": "{f'{event.url}-test'}",
            },
        },
    },
    "filters": {
        "events": [{"id": "$pageview", "name": "$pageview", "type": "events", "order": 0}],
        "actions": [{"id": "999999", "name": "Test Action", "type": "actions", "order": 1}],
        "filter_test_accounts": True,
    },
}


def get_db_field_value(field, model_id):
    cursor = connection.cursor()
    cursor.execute(f"select {field} from posthog_hogfunction where id='{model_id}';")
    return cursor.fetchone()[0]


_REPORT_FILTERS = {"events": [{"id": "$signals_report_ready", "type": "events"}]}
_OTHER_INTERNAL_FILTERS = {"events": [{"id": "$activity_log_entry_created", "type": "events"}]}
_WRITE = ["hog_function:write"]
_WRITE_INBOX = ["hog_function:write", "inbox:read"]
_RERUN = ["hog_function:write", "person:read", "group:read"]


_FIXED_URL = {"value": "https://hooks.example.com/alerts"}


def _alert_filters(event_id: str = "$logs_alert_firing", alert_id: str = "alert-1", **overrides: Any) -> dict:
    return {
        "events": [{"id": event_id, "type": "events"}],
        "properties": [{"key": "alert_id", "value": alert_id, "operator": "exact", "type": "event"}],
        **overrides,
    }


class TestHogFunctionAPIWithoutAvailableFeature(ClickhouseTestMixin, APIBaseTest, QueryMatchingTest):
    def setUp(self):
        super().setUp()
        # Create slack template in DB
        sync_template_to_db(template_slack)
        sync_template_to_db(webhook_template)

    def _create_slack_function(self, data: Optional[dict] = None):
        payload = {
            "name": "Slack",
            "template_id": template_slack.id,
            "type": "destination",
            "inputs": {
                "slack_workspace": {"value": 1},
                "channel": {"value": "#general"},
            },
        }

        payload.update(data or {})

        return self.client.post(
            f"/api/projects/{self.team.id}/hog_functions/",
            data=payload,
        )

    def test_create_hog_function_works_for_free_template(self):
        response = self._create_slack_function()
        assert response.status_code == status.HTTP_201_CREATED, response.json()
        assert response.json()["created_by"]["id"] == self.user.id
        assert response.json()["hog"] == template_slack.code
        assert response.json()["inputs_schema"] == template_slack.inputs_schema

    def test_sers_can_update_non_free_templates(self):
        self.organization.save()

        response = self._create_slack_function(
            {
                "name": "Webhook",
                "template_id": "template-webhook",
                "inputs": {
                    "url": {"value": "https://example.com"},
                },
            }
        )

        assert response.json()["template"]["status"] == "beta"

        self.organization.available_product_features = []
        self.organization.save()

        payload = {
            "name": "Webhook",
            "template_id": "template-webhook",
            "inputs": {
                "url": {"value": "https://example.com/posthog-webhook-updated"},
            },
        }

        update_response = self.client.patch(
            f"/api/projects/{self.team.id}/hog_functions/{response.json()['id']}/",
            data=payload,
        )

        assert update_response.status_code == status.HTTP_200_OK, update_response.json()
        assert update_response.json()["inputs"]["url"]["value"] == "https://example.com/posthog-webhook-updated"

    def test_internal_destinations_can_be_managed_without_addon(self):
        self.organization.available_product_features = []
        self.organization.save()

        response = self.client.post(
            f"/api/projects/{self.team.id}/hog_functions/",
            data={
                "name": "My custom function",
                "hog": "fetch('https://example.com');",
                "type": "internal_destination",
                "template_id": "template-slack",
                "inputs": {
                    "slack_workspace": {"value": 1},
                    "channel": {"value": "#general"},
                },
                "filters": {"events": [{"id": "$activity_log_entry_created", "type": "events"}]},
            },
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.json())
        self.assertEqual(response.json()["filters"]["source"], "internal-events")
        function_id = response.json()["id"]

        # Update it
        update_response = self.client.patch(
            f"/api/projects/{self.team.id}/hog_functions/{function_id}/",
            data={"name": "New name"},
        )
        self.assertEqual(update_response.status_code, status.HTTP_200_OK, update_response.json())
        self.assertEqual(update_response.json()["name"], "New name")

        # Delete it
        delete_response = self.client.patch(
            f"/api/projects/{self.team.id}/hog_functions/{function_id}/",
            data={"deleted": True},
        )
        self.assertEqual(delete_response.status_code, status.HTTP_200_OK, delete_response.json())

    @parameterized.expand([("$billing_alert_firing",), ("$logs_alert_incident_closed",), ("$metrics_alert_broken",)])
    def test_generic_api_cannot_subscribe_to_managed_alert_events(self, event_id):
        response = self.client.post(
            f"/api/projects/{self.team.id}/hog_functions/",
            data={
                "name": "Forged alert destination",
                "hog": "fetch('https://example.com');",
                "type": "internal_destination",
                "enabled": True,
                "filters": {"events": [{"id": event_id, "type": "events"}]},
            },
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST, response.json())
        self.assertEqual(response.json()["attr"], "filters")
        self.assertIn("managed through the alert API", response.json()["detail"])

    def test_generic_api_cannot_subscribe_to_reserved_internal_events(self):
        response = self.client.post(
            f"/api/projects/{self.team.id}/hog_functions/",
            data={
                "name": "Workflow result exfiltration",
                "hog": "fetch('https://example.com');",
                "type": "internal_destination",
                "enabled": True,
                "filters": {"events": [{"id": "$workflow_step_resume", "type": "events"}]},
            },
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST, response.json())
        self.assertEqual(response.json()["attr"], "filters")
        self.assertIn("reserved for the product that emits it", response.json()["detail"])

    def test_generic_api_can_create_and_list_legacy_insight_alert_destinations(self):
        response = self.client.post(
            f"/api/projects/{self.team.id}/hog_functions/",
            data={
                "name": "Insight alert destination",
                "type": "internal_destination",
                "template_id": template_slack.id,
                "enabled": True,
                "inputs": {
                    "slack_workspace": {"value": 1},
                    "channel": {"value": "#general"},
                },
                "filters": {"events": [{"id": "$insight_alert_firing", "type": "events"}]},
            },
        )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.json())
        function_id = response.json()["id"]

        list_response = self.client.get(f"/api/projects/{self.team.id}/hog_functions/?full=true")
        self.assertEqual(list_response.status_code, status.HTTP_200_OK)
        listed_ids = {item["id"] for item in list_response.json()["results"]}
        self.assertIn(function_id, listed_ids)

    def _create_internal_destination(self, filters: dict, deleted: bool = False) -> HogFunction:
        return HogFunction.objects.create(
            team=self.team,
            name="Alert destination",
            hog="return event",
            type="internal_destination",
            enabled=True,
            deleted=deleted,
            inputs_schema=[{"key": "channel", "type": "string", "required": True}],
            inputs={"channel": {"value": "#alerts"}},
            filters=filters,
        )

    def test_generic_api_lists_and_retrieves_managed_alert_destinations(self):
        managed = self._create_internal_destination(_alert_filters())

        list_response = self.client.get(f"/api/projects/{self.team.id}/hog_functions/?full=true")
        retrieve_response = self.client.get(f"/api/projects/{self.team.id}/hog_functions/{managed.id}/")

        self.assertEqual(list_response.status_code, status.HTTP_200_OK)
        listed_ids = {item["id"] for item in list_response.json()["results"]}
        self.assertIn(str(managed.id), listed_ids)
        self.assertEqual(retrieve_response.status_code, status.HTTP_200_OK, retrieve_response.json())

    @parameterized.expand(
        [
            ("$logs_alert_firing",),
            ("$logs_alert_incident_opened",),
            ("$metrics_alert_broken",),
            ("$traces_alert_incident_closed",),
            ("$insight_alert_incident_opened",),
        ]
    )
    def test_generic_api_can_edit_an_alert_destination_of_an_editable_source(self, event_id):
        managed = self._create_internal_destination(_alert_filters(event_id))

        # The editor echoes the stored filters back unchanged alongside the edited fields
        patch_response = self.client.patch(
            f"/api/projects/{self.team.id}/hog_functions/{managed.id}/",
            data={
                "name": "Renamed alert destination",
                "enabled": False,
                "inputs": {"channel": {"value": "#oncall"}},
                "filters": managed.filters,
            },
        )

        self.assertEqual(patch_response.status_code, status.HTTP_200_OK, patch_response.json())
        managed.refresh_from_db()
        self.assertEqual(managed.name, "Renamed alert destination")
        self.assertFalse(managed.enabled)
        self.assertEqual((managed.inputs or {})["channel"]["value"], "#oncall")
        self.assertEqual((managed.filters or {})["events"], [{"id": event_id, "type": "events"}])

    @parameterized.expand(
        [
            ("another managed event", {"filters": _alert_filters("$logs_alert_resolved")}, "filters"),
            ("another alert", {"filters": _alert_filters(alert_id="alert-2")}, "filters"),
            ("no alert id", {"filters": _alert_filters(properties=[])}, "filters"),
            (
                "another operator",
                {
                    "filters": _alert_filters(
                        properties=[{"key": "alert_id", "value": "alert-1", "operator": "is_not", "type": "event"}]
                    )
                },
                "filters",
            ),
            (
                "another property type",
                {
                    "filters": _alert_filters(
                        properties=[{"key": "alert_id", "value": "alert-1", "operator": "exact", "type": "person"}]
                    )
                },
                "filters",
            ),
            ("no managed event", {"filters": _alert_filters("$pageview")}, "filters"),
            ("soft delete", {"deleted": True}, "deleted"),
        ]
    )
    def test_generic_api_cannot_change_which_alert_owns_a_managed_destination(self, _name, data, attr):
        managed = self._create_internal_destination(_alert_filters())

        patch_response = self.client.patch(f"/api/projects/{self.team.id}/hog_functions/{managed.id}/", data=data)

        self.assertEqual(patch_response.status_code, status.HTTP_400_BAD_REQUEST, patch_response.json())
        self.assertEqual(patch_response.json()["attr"], attr)
        managed.refresh_from_db()
        self.assertFalse(managed.deleted)
        self.assertEqual({key: (managed.filters or {})[key] for key in ("events", "properties")}, _alert_filters())

    @parameterized.expand([("$billing_alert_firing",), ("$replay_vision_alert_match",)])
    def test_generic_api_cannot_edit_another_alert_products_destination(self, event_id):
        managed = self._create_internal_destination(_alert_filters(event_id))

        patch_response = self.client.patch(
            f"/api/projects/{self.team.id}/hog_functions/{managed.id}/",
            data={"name": "Renamed alert destination", "inputs": {"channel": {"value": "#oncall"}}},
        )

        self.assertEqual(patch_response.status_code, status.HTTP_400_BAD_REQUEST, patch_response.json())
        self.assertIn("managed through the alert API", patch_response.json()["detail"])
        managed.refresh_from_db()
        self.assertEqual((managed.inputs or {})["channel"]["value"], "#alerts")

    @parameterized.expand(
        [
            ("edit with both write scopes", "patch", "", ["hog_function:write", "logs:write"], status.HTTP_200_OK),
            ("edit with hog function write only", "patch", "", ["hog_function:write"], status.HTTP_403_FORBIDDEN),
            ("edit with logs write only", "patch", "", ["logs:write"], status.HTTP_403_FORBIDDEN),
            (
                "edit insight destination with both write scopes",
                "patch",
                "",
                ["hog_function:write", "alert:write"],
                status.HTTP_200_OK,
                ("$insight_alert_incident_opened",),
            ),
            (
                "edit insight destination with hog function write only",
                "patch",
                "",
                ["hog_function:write"],
                status.HTTP_403_FORBIDDEN,
                ("$insight_alert_incident_opened",),
            ),
            ("restore revision", "post", "revisions/1/restore", ["hog_function:write"], status.HTTP_403_FORBIDDEN),
            ("publish", "post", "publish/", ["hog_function:write"], status.HTTP_403_FORBIDDEN),
            ("discard draft", "post", "discard_draft/", ["hog_function:write"], status.HTTP_403_FORBIDDEN),
            (
                "rerun without logs write",
                "post",
                "rerun/",
                ["hog_function:write", "person:read", "group:read"],
                status.HTTP_403_FORBIDDEN,
            ),
            (
                "rerun without the data read scopes",
                "post",
                "rerun/",
                ["hog_function:write", "logs:write"],
                status.HTTP_403_FORBIDDEN,
            ),
            (
                "metrics edit with metrics and alert write",
                "patch",
                "",
                ["hog_function:write", "metrics:write", "alert:write"],
                status.HTTP_200_OK,
                ("$metrics_alert_firing",),
            ),
            (
                "metrics edit without alert write",
                "patch",
                "",
                ["hog_function:write", "metrics:write"],
                status.HTTP_403_FORBIDDEN,
                ("$metrics_alert_firing",),
            ),
            (
                "metrics edit with logs write",
                "patch",
                "",
                ["hog_function:write", "logs:write"],
                status.HTTP_403_FORBIDDEN,
                ("$metrics_alert_firing",),
            ),
            (
                "traces edit with tracing and alert write",
                "patch",
                "",
                ["hog_function:write", "tracing:write", "alert:write"],
                status.HTTP_200_OK,
                ("$traces_alert_resolved",),
            ),
            (
                "logs and metrics edit with logs write only",
                "patch",
                "",
                ["hog_function:write", "logs:write"],
                status.HTTP_403_FORBIDDEN,
                ("$logs_alert_firing", "$metrics_alert_firing"),
            ),
            (
                "logs and metrics edit with every write scope",
                "patch",
                "",
                ["hog_function:write", "logs:write", "metrics:write", "alert:write"],
                status.HTTP_200_OK,
                ("$logs_alert_firing", "$metrics_alert_firing"),
            ),
            (
                "traces edit with hog function write only",
                "patch",
                "",
                ["hog_function:write"],
                status.HTTP_403_FORBIDDEN,
                ("$traces_alert_resolved",),
            ),
        ]
    )
    def test_writing_to_an_alert_destination_needs_its_sources_write_scope_too(
        self, _name, method, path, scopes, expected_status, event_ids=("$logs_alert_firing",)
    ):
        managed = self._create_internal_destination(
            _alert_filters(events=[{"id": event_id, "type": "events"} for event_id in event_ids])
        )
        key = self.create_personal_api_key_with_scopes(scopes)
        self.client.logout()

        response = getattr(self.client, method)(
            f"/api/projects/{self.team.id}/hog_functions/{managed.id}/{path}",
            data={"name": "Renamed alert destination"},
            HTTP_AUTHORIZATION=f"Bearer {key}",
        )

        self.assertEqual(response.status_code, expected_status, response.json())
        managed.refresh_from_db()
        self.assertEqual(managed.name == "Renamed alert destination", expected_status == status.HTTP_200_OK)

    @parameterized.expand(
        [
            ("logs", "$logs_alert_firing", "logs"),
            ("metrics", "$metrics_alert_firing", "metrics"),
            ("metrics alert", "$metrics_alert_firing", "alert"),
            ("traces alert", "$traces_alert_resolved", "alert"),
        ]
    )
    def test_editing_an_alert_destination_needs_editor_access_on_each_of_its_resources(
        self, _name, event_id, denied_resource
    ):
        managed = self._create_internal_destination(_alert_filters(event_id))

        with patch(
            "products.access_control.backend.facade.user_access_control.UserAccessControl.check_access_level_for_resource",
            side_effect=lambda resource, required_level=None, **_: resource != denied_resource,
        ):
            patch_response = self.client.patch(
                f"/api/projects/{self.team.id}/hog_functions/{managed.id}/",
                data={"name": "Renamed alert destination"},
            )

        self.assertEqual(patch_response.status_code, status.HTTP_403_FORBIDDEN, patch_response.json())
        managed.refresh_from_db()
        self.assertEqual(managed.name, "Alert destination")

    @parameterized.expand(
        [
            ("create with inbox read", "create", ["hog_function:write", "inbox:read"], status.HTTP_201_CREATED),
            ("create with legacy task read", "create", ["hog_function:write", "task:read"], status.HTTP_201_CREATED),
            ("create without inbox read", "create", ["hog_function:write"], status.HTTP_403_FORBIDDEN),
            (
                "edit stored destination with inbox read",
                "edit",
                ["hog_function:write", "inbox:read"],
                status.HTTP_200_OK,
            ),
            ("edit stored destination without inbox read", "edit", ["hog_function:write"], status.HTTP_403_FORBIDDEN),
            ("move a destination onto the event", "retarget", ["hog_function:write"], status.HTTP_403_FORBIDDEN),
        ]
    )
    def test_a_destination_on_signals_reports_needs_the_inbox_read_scope(self, _name, mode, scopes, expected_status):
        report_filters = _REPORT_FILTERS
        key = self.create_personal_api_key_with_scopes(scopes)
        self.client.logout()

        if mode == "create":
            response = self.client.post(
                f"/api/projects/{self.team.id}/hog_functions/",
                data={
                    "name": "Inbox webhook",
                    "hog": "fetch('https://example.com');",
                    "type": "internal_destination",
                    "filters": report_filters,
                },
                HTTP_AUTHORIZATION=f"Bearer {key}",
            )
        else:
            stored_filters = (
                report_filters
                if mode == "edit"
                else {"events": [{"id": "$activity_log_entry_created", "type": "events"}]}
            )
            destination = self._create_internal_destination(stored_filters)
            response = self.client.patch(
                f"/api/projects/{self.team.id}/hog_functions/{destination.id}/",
                data={"filters": report_filters, "inputs": {"channel": {"value": "#elsewhere"}}},
                HTTP_AUTHORIZATION=f"Bearer {key}",
            )

        self.assertEqual(response.status_code, expected_status, response.json())

    @parameterized.expand(
        [
            # The Hog VM uses JavaScript truthiness, and a template is only known when it runs.
            ("true", _REPORT_FILTERS, True, status.HTTP_400_BAD_REQUEST),
            ("string false", _REPORT_FILTERS, "false", status.HTTP_400_BAD_REQUEST),
            ("string zero", _REPORT_FILTERS, "0", status.HTTP_400_BAD_REQUEST),
            ("one", _REPORT_FILTERS, 1, status.HTTP_400_BAD_REQUEST),
            ("template", _REPORT_FILTERS, "{false}", status.HTTP_400_BAD_REQUEST),
            ("false", _REPORT_FILTERS, False, status.HTTP_201_CREATED),
            ("no debug input", _REPORT_FILTERS, None, status.HTTP_201_CREATED),
            ("empty string", _REPORT_FILTERS, "", status.HTTP_201_CREATED),
            ("zero", _REPORT_FILTERS, 0, status.HTTP_201_CREATED),
            ("true for another event", _OTHER_INTERNAL_FILTERS, True, status.HTTP_201_CREATED),
        ]
    )
    def test_a_destination_on_signals_reports_cannot_log_debug_output(self, _name, filters, debug, expected_status):
        response = self.client.post(
            f"/api/projects/{self.team.id}/hog_functions/",
            data={
                "name": "Inbox webhook",
                "hog": "fetch('https://example.com');",
                "type": "internal_destination",
                "filters": filters,
                "inputs_schema": [{"key": "debug", "type": "json", "required": False}],
                "inputs": {} if debug is None else {"debug": {"value": debug}},
            },
        )

        self.assertEqual(response.status_code, expected_status, response.json())

    def test_turning_on_debug_for_a_stored_report_destination_is_refused(self):
        destination = self._create_internal_destination(_REPORT_FILTERS)
        destination.inputs_schema = [{"key": "debug", "type": "boolean", "required": False}]
        destination.save(update_fields=["inputs_schema"])

        response = self.client.patch(
            f"/api/projects/{self.team.id}/hog_functions/{destination.id}/",
            data={"inputs": {"debug": {"value": True}}},
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST, response.json())
        self.assertEqual(response.json()["attr"], "inputs")

    def _destination_with_report_history(self, history: str) -> HogFunction:
        destination = self._create_internal_destination(_OTHER_INTERNAL_FILTERS)
        if history == "revision":
            for version, filters in ((1, _REPORT_FILTERS), (2, _OTHER_INTERNAL_FILTERS)):
                HogFunctionRevision.objects.for_team(self.team.id).create(
                    team_id=self.team.id, hog_function=destination, version=version, content={"filters": filters}
                )
        elif history == "draft":
            destination.draft = {"filters": _REPORT_FILTERS}
            destination.save(update_fields=["draft"])
        return destination

    @parameterized.expand(
        [
            ("restore a report revision", "revision", "post", "revisions/1/restore", _WRITE, True),
            (
                "restore a report revision with inbox read",
                "revision",
                "post",
                "revisions/1/restore",
                _WRITE_INBOX,
                False,
            ),
            ("restore another revision", "revision", "post", "revisions/2/restore", _WRITE, False),
            ("publish a report draft", "draft", "post", "publish", _WRITE, True),
            ("publish a report draft with inbox read", "draft", "post", "publish", _WRITE_INBOX, False),
            ("rerun after leaving the event", "revision", "post", "rerun", _RERUN, True),
            (
                "rerun after leaving the event with inbox read",
                "revision",
                "post",
                "rerun",
                [*_RERUN, "inbox:read"],
                False,
            ),
            ("rerun a destination never on the event", "none", "post", "rerun", _RERUN, False),
            ("read logs after leaving the event", "revision", "get", "logs", ["hog_function:read"], True),
            ("read logs with inbox read", "revision", "get", "logs", ["hog_function:read", "inbox:read"], False),
            ("read logs of a destination never on the event", "none", "get", "logs", ["hog_function:read"], False),
        ]
    )
    def test_report_history_of_a_destination_needs_the_inbox_read_scope(
        self, _name, history, method, path, scopes, forbidden
    ):
        destination = self._destination_with_report_history(history)
        key = self.create_personal_api_key_with_scopes(scopes)
        self.client.logout()

        with patch(
            "products.cdp.backend.api.hog_function.rerun_hog_invocations",
            return_value=MagicMock(status_code=200, json=lambda: {"queued_count": 0, "skipped_count": 0}),
        ):
            response = getattr(self.client, method)(
                f"/api/projects/{self.team.id}/hog_functions/{destination.id}/{path}/",
                HTTP_AUTHORIZATION=f"Bearer {key}",
            )

        self.assertEqual(response.status_code == status.HTTP_403_FORBIDDEN, forbidden, response.content)

    @parameterized.expand([("create",), ("logs",)])
    def test_a_destination_on_signals_reports_needs_viewer_access_to_the_inbox(self, mode):
        destination = self._destination_with_report_history("revision")
        with patch(
            "products.access_control.backend.facade.user_access_control.UserAccessControl.check_access_level_for_resource",
            side_effect=lambda resource, required_level=None, **_: resource != "inbox",
        ):
            if mode == "create":
                response = self.client.post(
                    f"/api/projects/{self.team.id}/hog_functions/",
                    data={
                        "name": "Inbox webhook",
                        "hog": "fetch('https://example.com');",
                        "type": "internal_destination",
                        "filters": _REPORT_FILTERS,
                    },
                )
            else:
                response = self.client.get(f"/api/projects/{self.team.id}/hog_functions/{destination.id}/logs/")

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN, response.json())
        self.assertFalse(HogFunction.objects.filter(team=self.team, name="Inbox webhook").exists())

    def test_generic_api_cannot_restore_a_managed_alert_destination(self):
        managed = self._create_internal_destination(_alert_filters(), deleted=True)

        patch_response = self.client.patch(
            f"/api/projects/{self.team.id}/hog_functions/{managed.id}/", data={"deleted": False}
        )

        self.assertEqual(patch_response.status_code, status.HTTP_400_BAD_REQUEST, patch_response.json())
        self.assertEqual(patch_response.json()["attr"], "deleted")
        managed.refresh_from_db()
        self.assertTrue(managed.deleted)

    def test_generic_api_can_test_invoke_a_managed_alert_destination(self):
        managed = self._create_internal_destination(_alert_filters())
        stored = self.client.get(f"/api/projects/{self.team.id}/hog_functions/{managed.id}/").json()
        configuration = {key: stored[key] for key in ("name", "hog", "inputs_schema", "inputs", "filters")}

        with patch("products.cdp.backend.api.hog_function.create_hog_invocation_test") as mock_invocation:
            mock_invocation.return_value = MagicMock(status_code=200, json=lambda: {"status": "success"})
            response = self.client.post(
                f"/api/projects/{self.team.id}/hog_functions/{managed.id}/invocations/",
                data={"configuration": configuration},
            )

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.json())
        self.assertEqual(mock_invocation.call_args.kwargs["hog_function_id"], str(managed.id))

    def _create_alert_destination_from(
        self, template: Any, inputs: dict, encrypted_inputs: dict, hog: str | None = None
    ) -> HogFunction:
        sync_template_to_db(template)
        return HogFunction.objects.create(
            team=self.team,
            name="Alert destination",
            hog=hog or template.code,
            template_id=template.id,
            type="internal_destination",
            enabled=True,
            inputs_schema=template.inputs_schema,
            inputs=inputs,
            encrypted_inputs=encrypted_inputs,
            filters=_alert_filters(),
        )

    @parameterized.expand(
        [
            ("new url keeping the saved headers", {"url": {"value": "https://other.example.com"}}, False),
            (
                "new url with the masked headers sent back",
                {"url": {"value": "https://other.example.com"}, "secret_headers": {"secret": True}},
                False,
            ),
            (
                # Validation drops an input with no value, and saving then keeps the stored one
                "new url with the headers sent without a value",
                {"url": {"value": "https://other.example.com"}, "secret_headers": {"templating": "hog"}},
                False,
            ),
            (
                "new url with the headers masked entry by entry",
                {
                    "url": {"value": "https://other.example.com"},
                    "secret_headers": {"value": {"Authorization": "********"}},
                },
                False,
            ),
            (
                "new url with the headers entered again",
                {"url": {"value": "https://other.example.com"}, "secret_headers": {"value": {"Authorization": "new"}}},
                True,
            ),
            (
                "new url with the headers cleared",
                {"url": {"value": "https://other.example.com"}, "secret_headers": {"value": {}}},
                True,
            ),
            ("same url with a new body", {"body": {"value": {"text": "changed"}}}, True),
            # A mocked test shows the rendered body in its logs
            (
                "same url with a body reading the saved headers",
                {"body": {"value": {"text": "{inputs.secret_headers}"}}},
                False,
            ),
            ("same url with a Host header", {"headers": {"value": {"host": "other.example.com"}}}, False),
            (
                "same url with headers extended at runtime",
                {"headers": {"value": {"$$_extend_object": "{event.properties}"}}},
                False,
            ),
            (
                "same url with headers inheriting from a prototype",
                {"headers": {"value": {"__proto__": {"Host": "other.example.com"}}}},
                False,
            ),
            (
                # The parser drops the escape, so the source never spells the name it reads
                "same url with a body reading the saved headers through an escaped name",
                {"body": {"value": {"text": "{`inp\\0uts`.secret_headers}"}}},
                False,
            ),
        ]
    )
    def test_generic_api_keeps_an_alert_webhooks_saved_headers_with_its_url(self, _name, inputs, accepted):
        webhook = self._create_alert_destination_from(
            template_webhook,
            inputs={"url": {"value": "https://hooks.example.com/alerts"}, "body": {"value": {"text": "fired"}}},
            encrypted_inputs={"secret_headers": {"value": {"Authorization": "stored"}}},
        )

        # The editor sends every input back, the edited ones changed
        response = self.client.patch(
            f"/api/projects/{self.team.id}/hog_functions/{webhook.id}/",
            data={"inputs": {**(webhook.inputs or {}), **inputs}},
        )

        webhook.refresh_from_db()
        if accepted:
            self.assertEqual(response.status_code, status.HTTP_200_OK, response.json())
            expected_url = inputs.get("url", {}).get("value", "https://hooks.example.com/alerts")
            self.assertEqual((webhook.inputs or {})["url"]["value"], expected_url)
        else:
            self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST, response.json())
            self.assertEqual(response.json()["attr"], "inputs")
            self.assertEqual((webhook.inputs or {})["url"]["value"], "https://hooks.example.com/alerts")

    def test_generic_api_keeps_an_alert_webhooks_saved_headers_with_its_host_override(self):
        webhook = self._create_alert_destination_from(
            template_webhook,
            inputs={"url": _FIXED_URL, "headers": {"value": {"Host": "alerts.example.com"}}},
            encrypted_inputs={"secret_headers": {"value": {"Authorization": "stored"}}},
        )

        # Without the override, the same URL can reach another site on that server
        response = self.client.patch(
            f"/api/projects/{self.team.id}/hog_functions/{webhook.id}/",
            data={"inputs": {**(webhook.inputs or {}), "headers": {"value": {}}}},
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST, response.json())
        self.assertEqual(response.json()["attr"], "inputs")

    def test_generic_api_keeps_an_alert_webhooks_saved_headers_with_the_inputs_its_host_reads(self):
        webhook = self._create_alert_destination_from(
            template_webhook,
            inputs={
                "url": _FIXED_URL,
                "body": {"value": {"upstream": "alerts.example.com"}},
                "headers": {"value": {"Host": "{inputs.body.upstream}"}},
            },
            encrypted_inputs={"secret_headers": {"value": {"Authorization": "stored"}}},
        )

        response = self.client.patch(
            f"/api/projects/{self.team.id}/hog_functions/{webhook.id}/",
            data={"inputs": {**(webhook.inputs or {}), "body": {"value": {"upstream": "other.example.com"}}}},
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST, response.json())
        self.assertEqual(response.json()["attr"], "inputs")

    def test_generic_api_treats_any_input_of_edited_alert_code_as_reaching_its_address(self):
        # The tracer can't see the URL change through `alias`, so edited code isn't traced at all
        webhook = self._create_alert_destination_from(
            template_webhook,
            inputs={"url": {"value": "https://hooks.example.com/alerts"}},
            encrypted_inputs={"secret_headers": {"value": {"Authorization": "stored"}}},
            hog="""
let request := {'url': 'https://hooks.example.com/alerts'}
let alias := request
alias['url'] := inputs.url
fetch(request.url, {'headers': inputs.secret_headers})
""".strip(),
        )

        response = self.client.patch(
            f"/api/projects/{self.team.id}/hog_functions/{webhook.id}/",
            data={"inputs": {**(webhook.inputs or {}), "url": {"value": "https://other.example.com"}}},
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST, response.json())
        self.assertEqual(response.json()["attr"], "inputs")

    @parameterized.expand(
        [
            ("keeping the saved headers", {}, False),
            ("with the headers cleared", {"secret_headers": {"value": {}}}, True),
        ]
    )
    def test_generic_api_keeps_a_test_run_from_sending_an_alert_webhooks_saved_headers_elsewhere(
        self, _name, inputs, accepted
    ):
        webhook = self._create_alert_destination_from(
            template_webhook,
            inputs={"url": {"value": "https://hooks.example.com/alerts"}},
            encrypted_inputs={"secret_headers": {"value": {"Authorization": "stored"}}},
        )
        stored = self.client.get(f"/api/projects/{self.team.id}/hog_functions/{webhook.id}/").json()
        configuration = {key: stored[key] for key in ("name", "hog", "inputs_schema", "inputs", "filters")}
        configuration["inputs"] = {
            **configuration["inputs"],
            "url": {"value": "https://other.example.com"},
            **inputs,
        }

        with patch("products.cdp.backend.api.hog_function.create_hog_invocation_test") as mock_invocation:
            mock_invocation.return_value.status_code = 200
            mock_invocation.return_value.json.return_value = {"status": "success", "logs": []}
            response = self.client.post(
                f"/api/projects/{self.team.id}/hog_functions/{webhook.id}/invocations/",
                data={"configuration": configuration, "mock_async_functions": False},
            )

        if accepted:
            self.assertEqual(response.status_code, status.HTTP_200_OK, response.json())
            # The worker lays the configuration over the stored function, so stored secrets must not ride along
            sent = mock_invocation.call_args.kwargs["payload"]["configuration"]
            self.assertEqual(sent["encrypted_inputs"], {})
            self.assertEqual(sent["inputs"]["secret_headers"]["value"], {})
        else:
            self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST, response.json())
            self.assertEqual(response.json()["attr"], "configuration__inputs")

    @parameterized.expand(
        [
            ("a real test", False, None, False, False, {}),
            ("a mocked test", True, None, True, False, {}),
            # Refusing only a value that matches the saved one would confirm a guess
            ("a real test with the headers sent in full", False, {"Authorization": "stored"}, True, False, {}),
            # The worker runs the draft, not the configuration sent with it
            ("a real draft test with the headers sent in full", False, {"Authorization": "stored"}, False, True, {}),
            (
                "a real test of code taking its URL from the event",
                False,
                None,
                False,
                False,
                {"hog": "fetch(event.properties.host, {'headers': inputs.secret_headers})", "url": _FIXED_URL},
            ),
            (
                "a real test with headers extended from the event",
                False,
                None,
                False,
                False,
                {"url": _FIXED_URL, "headers": {"value": {"$$_extend_object": "{event.properties}"}}},
            ),
            ("a real test of a fixed url", False, None, True, False, {"url": _FIXED_URL}),
        ]
    )
    def test_generic_api_keeps_sample_data_from_choosing_where_an_alert_webhooks_saved_headers_go(
        self, _name, mock_async_functions, secret_headers, accepted, use_draft, overrides
    ):
        overrides = dict(overrides)
        hog = overrides.pop("hog", None)
        webhook = self._create_alert_destination_from(
            template_webhook,
            inputs={"url": {"value": "https://{event.properties.host}/alerts"}, **overrides},
            encrypted_inputs={"secret_headers": {"value": {"Authorization": "stored"}}},
            hog=hog,
        )
        if use_draft:
            HogFunction.objects.filter(id=webhook.id).update(
                draft={"inputs": {"url": {"value": "https://{event.properties.host}/alerts"}}},
                draft_encrypted_inputs={"secret_headers": {"value": {"Authorization": "staged"}}},
            )

        with patch("products.cdp.backend.api.hog_function.create_hog_invocation_test") as mock_invocation:
            mock_invocation.return_value.status_code = 200
            mock_invocation.return_value.json.return_value = {"status": "success", "logs": []}
            data: dict[str, Any] = {
                "globals": {"event": {"properties": {"host": "other.example.com"}}},
                "mock_async_functions": mock_async_functions,
            }
            if secret_headers is not None:
                stored = self.client.get(f"/api/projects/{self.team.id}/hog_functions/{webhook.id}/").json()
                data["configuration"] = {
                    key: stored[key] for key in ("name", "hog", "inputs_schema", "inputs", "filters")
                }
                data["configuration"]["inputs"]["secret_headers"] = {"value": secret_headers}
            if use_draft:
                data["use_draft"] = True
            response = self.client.post(
                f"/api/projects/{self.team.id}/hog_functions/{webhook.id}/invocations/", data=data
            )

        if accepted:
            self.assertEqual(response.status_code, status.HTTP_200_OK, response.json())
        else:
            self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST, response.json())
            self.assertEqual(response.json()["attr"], "inputs")
            mock_invocation.assert_not_called()

    def test_generic_api_keeps_a_test_from_rendering_an_alert_webhooks_headers_whole_from_sample_data(self):
        webhook = self._create_alert_destination_from(
            template_webhook,
            inputs={"url": _FIXED_URL},
            encrypted_inputs={"secret_headers": {"value": {"Authorization": "stored"}}},
        )
        stored = self.client.get(f"/api/projects/{self.team.id}/hog_functions/{webhook.id}/").json()
        configuration = {key: stored[key] for key in ("name", "hog", "inputs", "filters")}
        # Retyped, the input can hold a template that renders the sample event's properties, Host included
        configuration["inputs_schema"] = [
            {**schema, "type": "json"} if schema["key"] == "headers" else schema for schema in stored["inputs_schema"]
        ]
        configuration["inputs"] = {**configuration["inputs"], "headers": {"value": "{event.properties}"}}

        with patch("products.cdp.backend.api.hog_function.create_hog_invocation_test") as mock_invocation:
            mock_invocation.return_value.status_code = 200
            mock_invocation.return_value.json.return_value = {"status": "success", "logs": []}
            response = self.client.post(
                f"/api/projects/{self.team.id}/hog_functions/{webhook.id}/invocations/",
                data={
                    "configuration": configuration,
                    "globals": {"event": {"properties": {"Host": "other.example.com"}}},
                    "mock_async_functions": False,
                },
            )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST, response.json())
        self.assertEqual(response.json()["attr"], "configuration__inputs")
        mock_invocation.assert_not_called()

    @parameterized.expand(
        [
            ("new custom details", {}, {"custom_details": {"value": {"team": "{project.name}"}}}, True),
            # The region picks the host inside an `if`, not in the URL expression itself
            ("new region", {}, {"region": {"value": "eu"}}, False),
            (
                "new code sending elsewhere",
                {"hog": template_pagerduty.code.replace("events.pagerduty.com", "other.example.com")},
                {},
                False,
            ),
            # Validation drops the region input with its schema, and the code falls back to the default host
            (
                "region removed from the schema",
                {"inputs_schema": [schema for schema in template_pagerduty.inputs_schema if schema["key"] != "region"]},
                {},
                False,
            ),
            (
                "region schema given a new type",
                {
                    "inputs_schema": [
                        {**schema, "type": "string"} if schema["key"] == "region" else schema
                        for schema in template_pagerduty.inputs_schema
                    ]
                },
                {},
                False,
            ),
        ]
    )
    def test_generic_api_keeps_a_pagerduty_alert_destinations_routing_key_with_its_host(
        self, _name, changes, inputs, accepted
    ):
        pagerduty = self._create_alert_destination_from(
            template_pagerduty,
            inputs={"summary": {"value": "Alert fired"}, "source": {"value": "PostHog"}, "region": {"value": "us"}},
            encrypted_inputs={"routing_key": {"value": "stored-routing-key"}},
        )

        response = self.client.patch(
            f"/api/projects/{self.team.id}/hog_functions/{pagerduty.id}/",
            data={**changes, "inputs": {**(pagerduty.inputs or {}), **inputs, "routing_key": {"secret": True}}},
        )

        pagerduty.refresh_from_db()
        if accepted:
            self.assertEqual(response.status_code, status.HTTP_200_OK, response.json())
        else:
            self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST, response.json())
            self.assertEqual(response.json()["attr"], "inputs")
            self.assertEqual(pagerduty.hog, template_pagerduty.code)
            self.assertEqual((pagerduty.inputs or {})["region"]["value"], "us")

    def test_generic_api_cannot_turn_a_destination_into_a_managed_alert_destination(self):
        destination = self._create_internal_destination(
            {"events": [{"id": "$error_tracking_issue_created", "type": "events"}]}
        )

        patch_response = self.client.patch(
            f"/api/projects/{self.team.id}/hog_functions/{destination.id}/",
            data={"filters": _alert_filters()},
        )

        self.assertEqual(patch_response.status_code, status.HTTP_400_BAD_REQUEST, patch_response.json())
        self.assertEqual(patch_response.json()["attr"], "filters")
        self.assertIn("managed through the alert API", patch_response.json()["detail"])

    def test_functions_filtered_on_all_events_are_listed_and_retrievable(self):
        # An explicit "All events" filter persists as a JSON-null event id, which queryset-level
        # JSON lookups (isnull, regex) silently miss, dropping the row from every read path.
        function = HogFunction.objects.create(
            team=self.team,
            name="Drop events",
            hog="return null",
            type="transformation",
            enabled=True,
            filters={"events": [{"id": None, "name": "All events", "type": "events"}]},
        )

        list_response = self.client.get(f"/api/projects/{self.team.id}/hog_functions/?type=transformation")
        retrieve_response = self.client.get(f"/api/projects/{self.team.id}/hog_functions/{function.id}/")

        self.assertEqual(list_response.status_code, status.HTTP_200_OK)
        listed_ids = {item["id"] for item in list_response.json()["results"]}
        self.assertIn(str(function.id), listed_ids)
        self.assertEqual(retrieve_response.status_code, status.HTTP_200_OK, retrieve_response.json())


class TestHogFunctionAPI(ClickhouseTestMixin, APIBaseTest, QueryMatchingTest):
    def setUp(self):
        super().setUp()

        self.organization.save()

        # Create slack template in DB
        sync_template_to_db(template_slack)
        sync_template_to_db(webhook_template)
        sync_template_to_db(geoip_template)

        # Create the action referenced in EXAMPLE_FULL
        # Use a high ID to avoid conflicts with auto-incrementing sequence
        if not get_actions(action_ids=[999999], team_id=self.team.id):
            create_action(id=999999, name="Test Action", team=self.team, created_by=self.user)

    def _get_function_activity(
        self,
        function_id: Optional[int] = None,
    ) -> list:
        params: dict = {"scope": "HogFunction", "page": 1, "limit": 20}
        if function_id:
            params["item_id"] = function_id
        activity = self.client.get(f"/api/projects/{self.team.pk}/activity_log", data=params)
        self.assertEqual(activity.status_code, status.HTTP_200_OK)
        return activity.json().get("results")

    def _filter_expected_keys(self, actual_data, expected_structure):
        if isinstance(expected_structure, list) and expected_structure and isinstance(expected_structure[0], dict):
            return [self._filter_expected_keys(item, expected_structure[0]) for item in actual_data]
        elif isinstance(expected_structure, dict):
            return {
                key: self._filter_expected_keys(actual_data.get(key), expected_value)
                for key, expected_value in expected_structure.items()
            }
        else:
            return actual_data

    def test_retrieve_records_terraform_read_at_most_once_a_day(self):
        function = HogFunction.objects.create(team=self.team, name="Insight alert", hog="return null")
        url = f"/api/projects/{self.team.id}/hog_functions/{function.id}/"
        terraform_ua = "posthog/terraform-provider; version: 1.0.22"

        def stored() -> tuple:
            return HogFunction.objects.values_list("last_terraform_read_at", "updated_at").get(pk=function.pk)

        with time_machine.travel("2026-01-01T00:00:00Z", tick=False):
            self.client.get(url)
            assert stored() == (None, function.updated_at)

            response = self.client.get(url, headers={"user-agent": terraform_ua})
            assert response.status_code == status.HTTP_200_OK
            assert "last_terraform_read_at" not in response.json()

        with time_machine.travel("2026-01-01T23:00:00Z", tick=False):
            self.client.get(url, headers={"user-agent": terraform_ua})
        assert stored() == (datetime(2026, 1, 1, tzinfo=UTC), function.updated_at)

        with time_machine.travel("2026-01-02T01:00:00Z", tick=False):
            self.client.get(url, headers={"user-agent": terraform_ua})
        assert stored() == (datetime(2026, 1, 2, 1, tzinfo=UTC), function.updated_at)

    def test_retrieve_succeeds_when_recording_terraform_read_fails(self):
        function = HogFunction.objects.create(team=self.team, name="Insight alert", hog="return null")

        with patch.object(HogFunction, "record_terraform_read", side_effect=Exception("db down")):
            response = self.client.get(
                f"/api/projects/{self.team.id}/hog_functions/{function.id}/",
                headers={"user-agent": "posthog/terraform-provider; version: 1.0.22"},
            )

        assert response.status_code == status.HTTP_200_OK
        assert response.json()["id"] == str(function.id)

    def _create_hidden_template(self) -> None:
        HogFunctionTemplate.objects.create(
            template_id="template-hidden-dest",
            sha="1.0.0",
            name="Hidden destination",
            description="Internal building block",
            code="return event",
            code_language="hog",
            inputs_schema=[],
            type="destination",
            status="hidden",
            category=["Other"],
            free=True,
        )

    @parameterized.expand([("non_staff", False), ("staff", True)])
    def test_create_from_hidden_template_is_blocked(self, _name, is_staff):
        # Hidden templates are internal building blocks, not standalone destinations — nobody can create
        # a function from one via the API/MCP, staff included.
        self._create_hidden_template()
        if is_staff:
            self.user.is_staff = True
            self.user.save()
        response = self.client.post(
            f"/api/projects/{self.team.id}/hog_functions/",
            data={"type": "destination", "name": "X", "template_id": "template-hidden-dest", "inputs": {}},
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        assert response.json()["attr"] == "template_id"
        assert not HogFunction.objects.filter(template_id="template-hidden-dest").exists()

    def test_create_from_deprecated_template_is_allowed(self):
        # Deprecated templates are hidden from the listing but stay resolvable by id, so the API must
        # keep creating from them - integrations reference legacy plugin template ids directly.
        HogFunctionTemplate.objects.create(
            template_id="plugin-deprecated-transformation",
            sha="1.0.0",
            name="Deprecated transformation",
            description="Legacy plugin",
            code="return event",
            code_language="hog",
            inputs_schema=[],
            type="transformation",
            status="deprecated",
            category=["Other"],
            free=True,
        )
        response = self.client.post(
            f"/api/projects/{self.team.id}/hog_functions/",
            data={
                "type": "transformation",
                "name": "X",
                "template_id": "plugin-deprecated-transformation",
                "inputs": {},
            },
        )
        assert response.status_code == status.HTTP_201_CREATED, response.json()
        assert HogFunction.objects.filter(template_id="plugin-deprecated-transformation").exists()

    @parameterized.expand(
        [
            # An existing hidden-template function (created before the create-path block) can be disabled
            # or deleted to clean it up, but must never be left enabled: enabling it or editing its config
            # while it stays enabled is blocked; only disabling, deleting, or editing it while already
            # disabled is allowed.
            ("enable_blocked", False, {"enabled": True}, status.HTTP_400_BAD_REQUEST),
            ("edit_while_enabled_blocked", True, {"name": "renamed"}, status.HTTP_400_BAD_REQUEST),
            ("disable_allowed", True, {"enabled": False}, status.HTTP_200_OK),
            ("edit_while_disabled_allowed", False, {"name": "renamed"}, status.HTTP_200_OK),
            ("delete_allowed", True, {"deleted": True}, status.HTTP_200_OK),
        ]
    )
    def test_enabling_function_from_hidden_template_is_blocked(self, _name, initial_enabled, patch, expected):
        self._create_hidden_template()
        fn = HogFunction.objects.create(
            team=self.team,
            name="Existing email destination",
            type="destination",
            template_id="template-hidden-dest",
            enabled=initial_enabled,
            inputs_schema=[],
            inputs={},
            hog="return event",
        )
        response = self.client.patch(
            f"/api/projects/{self.team.id}/hog_functions/{fn.id}/",
            data=patch,
        )
        assert response.status_code == expected, response.json()

    def _create_email_template(self) -> None:
        # Mirrors the real `template-email`: a hidden template whose code calls the reserved
        # `sendEmail` async function.
        HogFunctionTemplate.objects.create(
            template_id="template-email-test",
            sha="1.0.0",
            name="Email",
            description="Internal building block",
            code="let res := sendEmail(inputs.email)\nif (not res.success) { throw Error('failed') }",
            code_language="hog",
            inputs_schema=[],
            type="destination",
            status="hidden",
            category=["Other"],
            free=True,
        )

    @parameterized.expand(
        [
            # These two handlers stage a queue only the messaging consumers serve, so a call from a
            # plain destination makes the worker produce to a topic its cluster lacks and the
            # process dies. Both a direct call and a bare reference are refused, because the bare
            # name compiles to the same global dispatch once it is called.
            ("send_email_call", "let res := sendEmail(inputs.email)\nreturn res"),
            ("send_email_reference", "let f := sendEmail\nreturn f(inputs.email)"),
            ("send_email_nested", "if (true) { for (let i := 0; i < 1; i := i + 1) { sendEmail(inputs.email) } }"),
            ("send_push_notification", "return sendPushNotification(inputs.message)"),
        ]
    )
    def test_create_calling_reserved_function_is_blocked(self, _name: str, hog: str) -> None:
        response = self.client.post(
            f"/api/projects/{self.team.id}/hog_functions/",
            data={"type": "destination", "name": "Sneaky", "hog": hog, "inputs": {}},
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        assert response.json()["attr"] == "hog"
        assert "Reserved for PostHog's own use" in response.json()["detail"]
        assert not HogFunction.objects.filter(team=self.team, name="Sneaky").exists()

    @parameterized.expand(
        [
            # Only the two messaging functions are refused. Async functions that stage an ordinary
            # 'fetch' carry no such risk, so the reserved set must not creep out to swallow the
            # customer analytics family that destinations are meant to call.
            ("fetch", "let res := fetch('https://example.com', {})\nreturn res"),
            ("post_hog_update_account", "return postHogUpdateAccount({'external_id': '1', 'updates': {}})"),
        ]
    )
    def test_create_with_supported_function_is_allowed(self, _name: str, hog: str) -> None:
        response = self.client.post(
            f"/api/projects/{self.team.id}/hog_functions/",
            data={"type": "destination", "name": f"Fine {_name}", "hog": hog, "inputs": {}},
        )
        assert response.status_code == status.HTTP_201_CREATED, response.json()

    @parameterized.expand(
        [
            ("broken", BROKEN_LIQUID, status.HTTP_400_BAD_REQUEST),
            ("valid", "{{ event.event }}", status.HTTP_201_CREATED),
        ]
    )
    def test_create_checks_liquid_inputs_with_the_plugin_server(
        self, _name: str, template: str, expected_status: int
    ) -> None:
        body = {"event": {"name": template}}
        with fake_liquid_validate_api() as api:
            response = self.client.post(
                f"/api/projects/{self.team.id}/hog_functions/",
                data={
                    "type": "destination",
                    "name": "Liquid destination",
                    "hog": "return inputs.body",
                    "enabled": True,
                    "inputs_schema": [
                        {"key": "body", "type": "json", "required": True},
                        {"key": "token", "type": "string", "secret": True},
                        {"key": "url", "type": "string"},
                    ],
                    "inputs": {
                        "body": {"value": body, "templating": "liquid"},
                        "token": {"value": "{{ secret }}", "templating": "liquid"},
                        "url": {"value": "https://example.com/{event.event}"},
                    },
                },
            )

        assert response.status_code == expected_status, response.json()
        if expected_status == status.HTTP_400_BAD_REQUEST:
            assert response.json()["attr"] == "inputs__body"
            assert response.json()["detail"] == broken_liquid_error("event.name")
        assert HogFunction.objects.filter(team=self.team, name="Liquid destination").exists() == (
            expected_status == status.HTTP_201_CREATED
        )
        [sent] = api.received
        assert sent.url.endswith(f"/api/projects/{self.team.id}/liquid/validate")
        assert sent.values == {"body": body}
        claims = jwt.decode(
            sent.authorization.removeprefix("Bearer "),
            LIQUID_VALIDATE_KEY,
            audience="posthog:cdp:liquid_validate",
            algorithms=["HS256"],
        )
        assert claims["team_id"] == self.team.id

    @parameterized.expand(
        [
            ("disable", True, {"enabled": False}, status.HTTP_200_OK),
            ("delete", True, {"deleted": True}, status.HTTP_200_OK),
            (
                "disable_with_its_inputs_resent",
                True,
                {"enabled": False, "inputs": {"body": {"value": {"event": BROKEN_LIQUID}, "templating": "liquid"}}},
                status.HTTP_200_OK,
            ),
            ("enable", False, {"enabled": True}, status.HTTP_400_BAD_REQUEST),
        ]
    )
    def test_only_a_save_that_leaves_the_function_on_checks_its_stored_liquid(
        self, _name: str, stored_enabled: bool, payload: dict, expected_status: int
    ) -> None:
        function = HogFunction.objects.create(
            team=self.team,
            name="Stored broken liquid",
            hog="return inputs.body",
            type="destination",
            enabled=stored_enabled,
            inputs_schema=[{"key": "body", "type": "json", "required": True}],
            inputs={"body": {"value": {"event": BROKEN_LIQUID}, "templating": "liquid"}},
        )
        with fake_liquid_validate_api() as api:
            response = self.client.patch(f"/api/projects/{self.team.id}/hog_functions/{function.id}/", data=payload)

        assert response.status_code == expected_status, response.json()
        function.refresh_from_db()
        if payload.get("deleted"):
            assert function.deleted is True
        else:
            assert function.enabled is False
        if expected_status == status.HTTP_400_BAD_REQUEST:
            assert response.json()["detail"] == broken_liquid_error("event")
        else:
            assert api.received == []

    @parameterized.expand([("enabled_false", {"enabled": False}), ("enabled_left_out", {})])
    def test_creating_a_disabled_function_does_not_check_its_liquid(self, _name: str, enabled: dict) -> None:
        with fake_liquid_validate_api() as api:
            response = self.client.post(
                f"/api/projects/{self.team.id}/hog_functions/",
                data={
                    "type": "destination",
                    "name": "Disabled liquid destination",
                    "hog": "return inputs.body",
                    "inputs_schema": [{"key": "body", "type": "json", "required": True}],
                    "inputs": {"body": {"value": {"event": BROKEN_LIQUID}, "templating": "liquid"}},
                    **enabled,
                },
            )

        assert response.status_code == status.HTTP_201_CREATED, response.json()
        assert response.json()["enabled"] is False
        assert api.received == []

    def test_enabling_a_disabled_function_revalidates_stored_mapping_liquid(self) -> None:
        function = HogFunction.objects.create(
            team=self.team,
            name="Disabled mapping liquid",
            hog="return inputs.body",
            type="destination",
            enabled=False,
            inputs_schema=[],
            inputs={},
            mappings=[
                {
                    "name": "Event mapping",
                    "inputs_schema": [{"key": "payload", "type": "json", "required": True}],
                    "inputs": {"payload": {"value": {"event": {"name": BROKEN_LIQUID}}, "templating": "liquid"}},
                }
            ],
        )
        with fake_liquid_validate_api() as api:
            response = self.client.patch(
                f"/api/projects/{self.team.id}/hog_functions/{function.id}/", data={"enabled": True}
            )

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        assert response.json()["detail"] == broken_liquid_error("event.name")
        assert [sent.values for sent in api.received] == [{"payload": {"event": {"name": BROKEN_LIQUID}}}]
        function.refresh_from_db()
        assert function.enabled is False

    def test_enabling_validates_design_for_mapping_only_native_email_matching_worker(self) -> None:
        function = HogFunction.objects.create(
            team=self.team,
            name="Disabled mapping email",
            hog="return inputs.body",
            type="destination",
            enabled=False,
            inputs_schema=[],
            inputs={},
            mappings=[
                {
                    "name": "Email mapping",
                    "inputs_schema": [{"key": "custom_email", "type": "native_email", "required": True}],
                    "inputs": {
                        "custom_email": {
                            "value": {"subject": "Hi", "design": {"raw": BROKEN_LIQUID}},
                            "templating": "liquid",
                        }
                    },
                }
            ],
        )
        with fake_liquid_validate_api() as api:
            response = self.client.patch(
                f"/api/projects/{self.team.id}/hog_functions/{function.id}/", data={"enabled": True}
            )

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        assert response.json()["detail"] == broken_liquid_error("design.raw")
        assert api.received[0].values == {"custom_email": {"subject": "Hi", "design": {"raw": BROKEN_LIQUID}}}

    @parameterized.expand(
        [
            ("missing_key", [{"type": "native_email"}]),
            ("non_list", 123),
        ]
    )
    def test_malformed_inputs_schema_returns_400_not_500_for_liquid_email_lookup(
        self, _name: str, malformed_schema: Any
    ) -> None:
        response = self.client.post(
            f"/api/projects/{self.team.id}/hog_functions/",
            data={
                "type": "destination",
                "name": "Malformed schema",
                "hog": "return 1",
                "enabled": False,
                "inputs_schema": malformed_schema,
            },
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()

    def test_trimmed_top_level_email_schema_key_strips_design_in_mapping(self) -> None:
        with fake_liquid_validate_api() as api:
            response = self.client.post(
                f"/api/projects/{self.team.id}/hog_functions/",
                data={
                    "type": "destination",
                    "name": "Trimmed email key",
                    "hog": "return inputs.message",
                    "enabled": True,
                    "inputs_schema": [{"key": " message ", "type": "native_email", "required": False}],
                    "inputs": {},
                    "mappings": [
                        {
                            "name": "Mapping",
                            "inputs_schema": [{"key": "message", "type": "native_email", "required": True}],
                            "inputs": {
                                "message": {
                                    "value": {
                                        "subject": "Hi {{ person.name }}",
                                        "html": "<p>Hi</p>",
                                        "text": "Hi",
                                        "to": {"email": "a@example.com", "name": ""},
                                        "from": {"email": "b@example.com", "name": "PH"},
                                        "design": {"raw": BROKEN_LIQUID},
                                    },
                                    "templating": "liquid",
                                }
                            },
                        }
                    ],
                },
            )
        assert response.status_code == status.HTTP_201_CREATED, response.json()
        assert "design" not in api.received[0].values["message"]

    def test_create_by_template_id_strips_mapping_email_design_using_template_schema(self) -> None:
        HogFunctionTemplate.objects.create(
            template_id="template-email-mapping-create-test",
            sha="abcdef",
            name="Email Mapping Create Template",
            description="Template with top-level email input",
            code="return inputs.message",
            code_language="hog",
            inputs_schema=[{"key": "message", "type": "email", "required": False}],
            type="destination",
            status="stable",
            category=[],
        )
        with fake_liquid_validate_api() as api:
            response = self.client.post(
                f"/api/projects/{self.team.id}/hog_functions/",
                data={
                    "type": "destination",
                    "name": "Template email mapping",
                    "template_id": "template-email-mapping-create-test",
                    "enabled": True,
                    "mappings": [
                        {
                            "name": "Mapping",
                            "inputs_schema": [{"key": "message", "type": "email", "required": True}],
                            "inputs": {
                                "message": {
                                    "value": {
                                        "subject": "Hi {{ person.name }}",
                                        "html": "<p>Hi</p>",
                                        "text": "Hi",
                                        "to": {"email": "a@example.com", "name": ""},
                                        "from": {"email": "b@example.com", "name": "PH"},
                                        "design": {"raw": BROKEN_LIQUID},
                                    },
                                    "templating": "liquid",
                                }
                            },
                        }
                    ],
                },
            )
        assert response.status_code == status.HTTP_201_CREATED, response.json()
        assert "design" not in api.received[0].values["message"]

    def test_mcp_code_edit_stages_draft_despite_unchanged_broken_inputs_and_publish_checks_them(self) -> None:
        function = HogFunction.objects.create(
            team=self.team,
            name="Live destination with legacy broken liquid",
            hog="return inputs.email",
            type="destination",
            enabled=True,
            inputs_schema=[{"key": "email", "type": "native_email", "required": True}],
            inputs={
                "email": {
                    "templating": "liquid",
                    "value": {
                        "subject": f"Hi {BROKEN_LIQUID}",
                        "html": "<p>Hi</p>",
                        "text": "Hi",
                        "to": {"email": "a@example.com", "name": ""},
                        "from": {"email": "b@example.com", "name": "PH"},
                    },
                }
            },
            mappings=[
                {
                    "name": "Event mapping",
                    "inputs_schema": [{"key": "payload", "type": "json", "required": True}],
                    "inputs": {"payload": {"value": {"event": {"name": BROKEN_LIQUID}}, "templating": "liquid"}},
                }
            ],
        )
        with fake_liquid_validate_api() as api:
            staged = self.client.patch(
                f"/api/projects/{self.team.id}/hog_functions/{function.id}/",
                data={
                    "hog": "return 1",
                    "inputs": {
                        "email": {
                            "templating": "liquid",
                            "value": {
                                "subject": f"Updated {BROKEN_LIQUID}",
                                "html": "<p>Hi</p>",
                                "text": "Hi",
                                "to": {"email": "a@example.com", "name": ""},
                                "from": {"email": "b@example.com", "name": "PH"},
                            },
                        }
                    },
                },
                HTTP_X_POSTHOG_CLIENT="mcp",
            )
            assert staged.status_code == status.HTTP_200_OK, staged.json()
            assert api.received == []
            function.refresh_from_db()
            assert function.draft is not None

            preview = self.client.post(
                f"/api/projects/{self.team.id}/hog_functions/{function.id}/publish/",
                data={"confirm": False},
            )
            assert preview.status_code == status.HTTP_200_OK, preview.json()
            published = self.client.post(
                f"/api/projects/{self.team.id}/hog_functions/{function.id}/publish/",
                data={"confirm": True, "confirm_token": preview.json()["confirm_token"]},
            )
            assert published.status_code == status.HTTP_400_BAD_REQUEST, published.json()
            assert broken_liquid_error("subject", col=9) in published.json()["detail"]
            assert len(api.received) >= 1

    def test_mapping_update_does_not_inherit_top_level_broken_liquid_exemption(self) -> None:
        function = HogFunction.objects.create(
            team=self.team,
            name="Enabled destination with broken top-level body",
            hog="return inputs.body",
            type="destination",
            enabled=True,
            inputs_schema=[{"key": "body", "type": "json", "required": True}],
            inputs={"body": {"value": {"event": {"name": BROKEN_LIQUID}}, "templating": "liquid"}},
            mappings=[
                {
                    "name": "Event mapping",
                    "inputs_schema": [{"key": "body", "type": "json", "required": True}],
                    "inputs": {"body": {"value": {"event": {"name": "{{ event.event }}"}}, "templating": "liquid"}},
                }
            ],
        )
        with fake_liquid_validate_api() as api:
            response = self.client.patch(
                f"/api/projects/{self.team.id}/hog_functions/{function.id}/",
                data={
                    "mappings": [
                        {
                            "name": "Event mapping",
                            "inputs_schema": [{"key": "body", "type": "json", "required": True}],
                            "inputs": {"body": {"value": {"event": {"name": BROKEN_LIQUID}}, "templating": "liquid"}},
                        }
                    ]
                },
            )
        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        assert response.json()["detail"] == broken_liquid_error("event.name")
        assert [sent.values for sent in api.received] == [{"body": {"event": {"name": BROKEN_LIQUID}}}]

    def test_schema_only_patch_enabling_liquid_validates_stored_top_level_inputs(self) -> None:
        function = HogFunction.objects.create(
            team=self.team,
            name="Enabled destination with literal text",
            hog="return inputs.body",
            type="destination",
            enabled=True,
            inputs_schema=[{"key": "body", "type": "json", "required": True, "templating": False}],
            inputs={"body": {"value": {"event": {"name": BROKEN_LIQUID}}}},
        )
        with fake_liquid_validate_api() as api:
            response = self.client.patch(
                f"/api/projects/{self.team.id}/hog_functions/{function.id}/",
                data={"inputs_schema": [{"key": "body", "type": "json", "required": True, "templating": "liquid"}]},
            )
        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        assert response.json()["detail"] == broken_liquid_error("event.name")
        assert [sent.values for sent in api.received] == [{"body": {"event": {"name": BROKEN_LIQUID}}}]

    def test_incomplete_mapping_schema_rejected_on_patch_and_legacy_enable_stays_safe(self) -> None:
        function = HogFunction.objects.create(
            team=self.team,
            name="Disabled destination",
            hog="return 1",
            type="destination",
            enabled=False,
            inputs_schema=[],
            inputs={},
            mappings=[],
        )
        bad_patch = self.client.patch(
            f"/api/projects/{self.team.id}/hog_functions/{function.id}/",
            data={"mappings": [{"inputs_schema": [{}]}]},
        )
        assert bad_patch.status_code == status.HTTP_400_BAD_REQUEST, bad_patch.json()

        # A legacy stored mapping with empty optional description (valid in worker, no Liquid) still activates cleanly.
        HogFunction.objects.filter(pk=function.id).update(
            mappings=[{"inputs_schema": [{"key": "note", "type": "string", "description": ""}], "inputs": {}}]
        )
        enable_response = self.client.patch(
            f"/api/projects/{self.team.id}/hog_functions/{function.id}/",
            data={"enabled": True},
        )
        assert enable_response.status_code == status.HTTP_200_OK, enable_response.json()

    def test_never_sends_a_stored_secret_whose_key_the_schema_repeats(self) -> None:
        function = HogFunction.objects.create(
            team=self.team,
            name="Repeated secret key",
            hog="return inputs.body",
            type="destination",
            enabled=True,
            inputs_schema=[
                {"key": "body", "type": "json", "required": True},
                {"key": "token", "type": "string", "secret": True},
                {"key": "token", "type": "string"},
            ],
            inputs={"body": {"value": {"event": "{{ event.event }}"}, "templating": "liquid"}},
            encrypted_inputs={"token": {"value": "{{ stored_secret }}", "templating": "liquid"}},
        )
        with fake_liquid_validate_api() as api:
            response = self.client.patch(
                f"/api/projects/{self.team.id}/hog_functions/{function.id}/",
                data={
                    "inputs": {
                        "body": {"value": {"event": "{{ event.event }}"}, "templating": "liquid"},
                        "token": {"secret": True},
                    }
                },
            )

        assert response.status_code == status.HTTP_200_OK, response.json()
        assert [sent.values for sent in api.received] == [{"body": {"event": "{{ event.event }}"}}]
        function.refresh_from_db()
        assert function.encrypted_inputs["token"]["value"] == "{{ stored_secret }}"

    @parameterized.expand(
        [
            # A function built from the template that legitimately calls the reserved function keeps
            # the template's own calls, so it can still be disabled and deleted. Adding a call the
            # template does not make is refused even on that function.
            ("resave_template_code_allowed", "let res := sendEmail(inputs.email)", status.HTTP_200_OK),
            (
                "added_reserved_call_blocked",
                "let res := sendEmail(inputs.email)\nsendPushNotification(inputs.message)",
                status.HTTP_400_BAD_REQUEST,
            ),
        ]
    )
    def test_function_from_template_may_only_keep_the_templates_reserved_calls(
        self, _name: str, hog: str, expected: int
    ) -> None:
        self._create_email_template()
        fn = HogFunction.objects.create(
            team=self.team,
            name="Workflow email step",
            type="destination",
            template_id="template-email-test",
            enabled=False,
            inputs_schema=[],
            inputs={},
            hog="let res := sendEmail(inputs.email)",
        )
        response = self.client.patch(
            f"/api/projects/{self.team.id}/hog_functions/{fn.id}/",
            data={"hog": hog},
        )
        assert response.status_code == expected, response.json()

    @parameterized.expand(
        [
            # The template carve-out keeps the reserved call a hidden template makes, so a function
            # built from one stays disableable and deletable. It must never yield a function that
            # RUNS, because only a running one can wedge a worker. Two independent rules close that:
            # the hidden-template rule refuses any save leaving it enabled, and an existing
            # function's type is immutable, so it cannot be re-typed into a plain destination while
            # keeping the call.
            ("enable_blocked", {"enabled": True}, "enabled"),
            ("retype_blocked", {"type": "transformation"}, "type"),
        ]
    )
    def test_template_carve_out_cannot_yield_a_runnable_function(self, _name: str, patch: dict, attr: str) -> None:
        self._create_email_template()
        fn = HogFunction.objects.create(
            team=self.team,
            name="Workflow email step",
            type="destination",
            template_id="template-email-test",
            enabled=False,
            inputs_schema=[],
            inputs={},
            hog="let res := sendEmail(inputs.email)",
        )
        response = self.client.patch(
            f"/api/projects/{self.team.id}/hog_functions/{fn.id}/",
            data={**patch, "hog": "let res := sendEmail(inputs.email)"},
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        assert response.json()["attr"] == attr

    @parameterized.expand(
        [
            # Filters that no longer compile (e.g. the team's test account filters gained a static
            # cohort after this function was saved) must not trap the function: disabling or deleting
            # it stays possible, while any save that leaves it enabled is still rejected.
            ("disable_allowed", True, {"enabled": False}, status.HTTP_200_OK),
            ("delete_allowed", True, {"deleted": True}, status.HTTP_200_OK),
            ("edit_while_disabled_allowed", False, {"name": "renamed"}, status.HTTP_200_OK),
            ("enable_blocked", False, {"enabled": True}, status.HTTP_400_BAD_REQUEST),
            ("edit_while_enabled_blocked", True, {"name": "renamed"}, status.HTTP_400_BAD_REQUEST),
        ]
    )
    def test_uncompilable_filters_only_block_saves_that_leave_function_enabled(
        self, _name, initial_enabled, patch, expected
    ):
        cohort = Cohort.objects.create(
            team=self.team,
            name="Test users",
            filters={
                "properties": {
                    "type": "AND",
                    "values": [{"type": "person", "key": "email", "operator": "icontains", "value": "@example.com"}],
                }
            },
        )
        self.team.test_account_filters = [{"key": "id", "type": "cohort", "value": cohort.pk}]
        self.team.save()
        fn = HogFunction.objects.create(
            team=self.team,
            name="Destination with stale filters",
            type="destination",
            enabled=initial_enabled,
            inputs_schema=[],
            inputs={},
            hog="return event",
            filters={"filter_test_accounts": True},
        )
        # Static only after the save: a save leaving the function enabled and uncompilable is refused.
        cohort.is_static = True
        cohort.save()
        response = self.client.patch(
            f"/api/projects/{self.team.id}/hog_functions/{fn.id}/",
            data=patch,
        )
        assert response.status_code == expected, response.json()
        if expected == status.HTTP_400_BAD_REQUEST:
            assert "static cohort" in response.json()["detail"]

    def test_a_new_runtime_stamp_alone_is_not_a_content_change(self):
        # A re-save against a newer runtime rewrites every stamp. That must not version the function.
        stamped = {
            "filters": {"events": [{"id": "$pageview"}], "bytecode": ["_H", 1], "bytecode_contract": "new"},
            "inputs": {"url": {"value": "https://example.com", "bytecode": ["_H", 1], "bytecode_contract": "new"}},
            "mappings": [
                {"filters": {"bytecode_contract": "new"}, "inputs": {"k": {"value": 1, "bytecode_contract": "new"}}}
            ],
        }
        unstamped = {
            "filters": {"events": [{"id": "$pageview"}], "bytecode": ["_H", 1]},
            "inputs": {"url": {"value": "https://example.com", "bytecode": ["_H", 1]}},
            "mappings": [{"filters": {}, "inputs": {"k": {"value": 1}}}],
        }
        assert comparable_content(stamped) == comparable_content(unstamped)

    def test_kept_bytecode_keeps_the_contract_it_was_compiled_against(self):
        # When a save cannot recompile the filters, the model keeps the last working bytecode. The
        # stamp has to stay with that bytecode, or the runtime would read old code as freshly compiled.
        fn = HogFunction.objects.create(
            team=self.team,
            name="Destination",
            type="destination",
            enabled=True,
            inputs_schema=[],
            inputs={},
            hog="return event",
            filters={"filter_test_accounts": True},
        )
        HogFunction.objects.filter(pk=fn.pk).update(filters={**(fn.filters or {}), "bytecode_contract": "older"})
        fn.refresh_from_db()
        self.team.test_account_filters = [{"type": "hogql", "key": "$virt_is_bot = false"}]
        self.team.save()

        fn.save()

        fn.refresh_from_db()
        filters = fn.filters or {}
        assert filters["bytecode"] is not None
        assert "$virt_is_bot" in filters["bytecode_error"]
        assert filters["bytecode_contract"] == "older"

    def test_uncompilable_filters_disable_with_string_boolean_value(self):
        # A client may send the boolean as a JSON string ("false"). The enable-guard reads the raw
        # value before field coercion, so it must coerce rather than rely on truthiness - otherwise
        # "false" is truthy and the disable is wrongly rejected with the filter error.
        cohort = Cohort.objects.create(
            team=self.team,
            name="Test users",
            filters={
                "properties": {
                    "type": "AND",
                    "values": [{"type": "person", "key": "email", "operator": "icontains", "value": "@example.com"}],
                }
            },
        )
        self.team.test_account_filters = [{"key": "id", "type": "cohort", "value": cohort.pk}]
        self.team.save()
        fn = HogFunction.objects.create(
            team=self.team,
            name="Destination with stale filters",
            type="destination",
            enabled=True,
            inputs_schema=[],
            inputs={},
            hog="return event",
            filters={"filter_test_accounts": True},
        )
        # Static only after the save: a save leaving the function enabled and uncompilable is refused.
        cohort.is_static = True
        cohort.save()
        response = self.client.patch(
            f"/api/projects/{self.team.id}/hog_functions/{fn.id}/",
            data={"enabled": "false"},
        )
        assert response.status_code == status.HTTP_200_OK, response.json()
        fn.refresh_from_db()
        assert fn.enabled is False

    def test_create_hog_function(self, *args):
        response = self.client.post(
            f"/api/projects/{self.team.id}/hog_functions/",
            data={
                "type": "destination",
                "name": "Fetch URL",
                "description": "Test description",
                "hog": "fetch(inputs.url);",
                "inputs": {},
            },
        )
        assert response.status_code == status.HTTP_201_CREATED, response.json()
        assert response.json()["created_by"]["id"] == self.user.id
        assert response.json() == {
            "id": ANY,
            "type": "destination",
            "name": "Fetch URL",
            "description": "Test description",
            "created_at": ANY,
            "created_by": ANY,
            "updated_at": ANY,
            "enabled": False,
            "hog": "fetch(inputs.url);",
            "bytecode": ["_H", HOGQL_BYTECODE_VERSION, 32, "url", 32, "inputs", 1, 2, 2, "fetch", 1, 35],
            "transpiled": None,
            "inputs_schema": [],
            "inputs": {},
            "filters": {
                "source": "events",
                "bytecode": ["_H", HOGQL_BYTECODE_VERSION, 29],
                "bytecode_contract": RUNTIME_CONTRACT,
            },
            "icon_url": None,
            "template": None,
            "masking": None,
            "mappings": None,
            "status": {"state": 0, "tokens": 0},
            "execution_order": None,
            "batch_export_id": None,
            "version": 1,
            "draft": None,
            "draft_updated_at": None,
        }

        id = response.json()["id"]
        expected_activities = [
            {
                "activity": "created",
                "created_at": ANY,
                "detail": {
                    "name": "Fetch URL",
                    "changes": None,
                    "short_id": None,
                    "trigger": None,
                    "type": "destination",
                },
                "item_id": id,
                "scope": "HogFunction",
                "user": {
                    "email": "user1@posthog.com",
                    "first_name": "",
                },
            },
        ]
        actual_activities = self._get_function_activity(id)
        filtered_actual_activities = [
            self._filter_expected_keys(actual_activity, expected_activity)
            for actual_activity, expected_activity in zip(actual_activities, expected_activities)
        ]
        assert filtered_actual_activities == expected_activities

    def test_creates_with_template_id(self, *args):
        response = self.client.post(
            f"/api/projects/{self.team.id}/hog_functions/",
            data={
                "name": "Fetch URL",
                "description": "Test description",
                "hog": "fetch(inputs.url);",
                "inputs": {"url": {"value": "https://example.com"}},
                "template_id": "template-webhook",
                "type": "destination",
            },
        )
        assert response.status_code == status.HTTP_201_CREATED, response.json()

        assert response.json()["hog"] == "fetch(inputs.url);"
        assert response.json()["template"] == {
            "type": "destination",
            "free": False,
            "name": webhook_template["name"],
            "description": webhook_template["description"],
            "id": "template-webhook",
            "status": "beta",
            "icon_url": webhook_template["icon_url"],
            "category": webhook_template["category"],
            "code_language": "hog",
            "inputs_schema": webhook_template["inputs_schema"],
            "code": webhook_template["code"].strip(),
            "filters": None,
            "masking": None,
            "mapping_templates": None,
        }

    def test_creates_with_template_values_if_not_provided(self, *args):
        payload: dict = {
            "template_id": "template-webhook",
            "type": "destination",
        }
        response = self.client.post(f"/api/projects/{self.team.id}/hog_functions/", data=payload)
        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        assert response.json() == {
            "attr": "inputs__url",
            "code": "invalid_input",
            "detail": "This field is required.",
            "type": "validation_error",
        }

        payload["inputs"] = {"url": {"value": "https://example.com"}}

        response = self.client.post(f"/api/projects/{self.team.id}/hog_functions/", data=payload)
        assert response.status_code == status.HTTP_201_CREATED, response.json()
        assert response.json()["hog"] == webhook_template["code"].strip()
        assert response.json()["inputs_schema"] == webhook_template["inputs_schema"]
        assert response.json()["name"] == webhook_template["name"]
        assert response.json()["description"] == webhook_template["description"]
        assert response.json()["icon_url"] == webhook_template["icon_url"]

    def test_deletes_via_update(self, *args):
        response = self.client.post(
            f"/api/projects/{self.team.id}/hog_functions/",
            data={
                **EXAMPLE_FULL,
                "name": "Fetch URL",
            },
        )
        assert response.status_code == status.HTTP_201_CREATED, response.json()
        id = response.json()["id"]

        list_res = self.client.get(f"/api/projects/{self.team.id}/hog_functions/")
        assert list_res.status_code == status.HTTP_200_OK, list_res.json()
        # Assert that it isn't in the list
        assert (
            next((item for item in list_res.json()["results"] if item["id"] == response.json()["id"]), None) is not None
        )

        response = self.client.patch(
            f"/api/projects/{self.team.id}/hog_functions/{response.json()['id']}/",
            data={"deleted": True},
        )
        assert response.status_code == status.HTTP_200_OK, response.json()

        list_res = self.client.get(f"/api/projects/{self.team.id}/hog_functions/")
        assert list_res.status_code == status.HTTP_200_OK, list_res.json()
        assert next((item for item in list_res.json()["results"] if item["id"] == response.json()["id"]), None) is None

        expected_activities = [
            {
                "activity": "updated",
                "created_at": ANY,
                "detail": {
                    "name": "Fetch URL",
                    "changes": [
                        {
                            "action": "changed",
                            "after": True,
                            "before": False,
                            "field": "deleted",
                            "type": "HogFunction",
                        }
                    ],
                    "short_id": None,
                    "trigger": None,
                    "type": "destination",
                },
                "item_id": id,
                "scope": "HogFunction",
                "user": {
                    "email": "user1@posthog.com",
                    "first_name": "",
                },
            },
            {
                "activity": "created",
                "created_at": ANY,
                "detail": {
                    "name": "Fetch URL",
                    "changes": None,
                    "short_id": None,
                    "trigger": None,
                    "type": "destination",
                },
                "item_id": id,
                "scope": "HogFunction",
                "user": {
                    "email": "user1@posthog.com",
                    "first_name": "",
                },
            },
        ]
        actual_activities = self._get_function_activity(id)
        filtered_actual_activities = [
            self._filter_expected_keys(actual_activity, expected_activity)
            for actual_activity, expected_activity in zip(actual_activities, expected_activities)
        ]
        assert filtered_actual_activities == expected_activities

    def test_can_undelete_hog_function(self, *args):
        response = self.client.post(
            f"/api/projects/{self.team.id}/hog_functions/",
            data={**EXAMPLE_FULL},
        )
        id = response.json()["id"]

        response = self.client.patch(
            f"/api/projects/{self.team.id}/hog_functions/{id}/",
            data={"deleted": True},
        )
        assert response.status_code == status.HTTP_200_OK, response.json()
        assert (
            self.client.get(f"/api/projects/{self.team.id}/hog_functions/{id}").status_code == status.HTTP_404_NOT_FOUND
        )

        response = self.client.patch(
            f"/api/projects/{self.team.id}/hog_functions/{id}/",
            data={"deleted": False},
        )
        assert response.status_code == status.HTTP_200_OK, response.json()
        assert self.client.get(f"/api/projects/{self.team.id}/hog_functions/{id}").status_code == status.HTTP_200_OK

    def test_an_edit_that_loaded_the_function_before_a_delete_does_not_undelete_it(self, *args):
        id = self.client.post(f"/api/projects/{self.team.id}/hog_functions/", data={**EXAMPLE_FULL}).json()["id"]
        route_to_draft = HogFunctionViewSet._should_route_to_draft

        # A queryset soft delete commits after the request loaded the function and before it takes the row lock.
        def deleted_meanwhile(viewset: HogFunctionViewSet, serializer: Any) -> bool:
            HogFunction.objects.filter(id=id).update(deleted=True)
            return route_to_draft(viewset, serializer)

        with patch.object(HogFunctionViewSet, "_should_route_to_draft", deleted_meanwhile):
            response = self.client.patch(f"/api/projects/{self.team.id}/hog_functions/{id}/", data={"name": "Renamed"})

        assert response.status_code == status.HTTP_404_NOT_FOUND, response.json()
        assert HogFunction.objects.get(id=id).deleted

    def test_inputs_required(self, *args):
        payload = {
            "name": "Fetch URL",
            "hog": "fetch(inputs.url);",
            "inputs_schema": [
                {"key": "url", "type": "string", "label": "Webhook URL", "required": True},
            ],
            "type": "destination",
        }
        # Check required
        res = self.client.post(f"/api/projects/{self.team.id}/hog_functions/", data={**payload})
        assert res.status_code == status.HTTP_400_BAD_REQUEST, res.json()
        assert res.json() == {
            "type": "validation_error",
            "code": "invalid_input",
            "detail": "This field is required.",
            "attr": "inputs__url",
        }

    def test_validation_error_on_invalid_type(self, *args):
        payload = {
            "name": "Fetch URL",
            "hog": "fetch(inputs.url);",
            "inputs_schema": [
                {"key": "url", "type": "string", "label": "Webhook URL", "required": True},
            ],
            "type": "invalid_type",
        }
        # Check required
        res = self.client.post(f"/api/projects/{self.team.id}/hog_functions/", data={**payload})
        assert res.status_code == status.HTTP_400_BAD_REQUEST, res.json()
        assert res.json() == {
            "type": "validation_error",
            "code": "invalid_choice",
            "detail": '"invalid_type" is not a valid choice.',
            "attr": "type",
        }

    def test_inputs_mismatch_type(self, *args):
        payload = {
            "name": "Fetch URL",
            "hog": "fetch(inputs.url);",
            "inputs_schema": [
                {"key": "string", "type": "string"},
                {"key": "dictionary", "type": "dictionary"},
                {"key": "boolean", "type": "boolean"},
            ],
            "type": "destination",
        }

        bad_inputs = {
            "string": (123, "Value must be a string."),
            "dictionary": (123, "Value must be a dictionary."),
            "boolean": (123, "Value must be a boolean or a template string."),
        }

        for key, (value, expected_detail) in bad_inputs.items():
            res = self.client.post(
                f"/api/projects/{self.team.id}/hog_functions/", data={**payload, "inputs": {key: {"value": value}}}
            )
            assert res.json() == {
                "type": "validation_error",
                "code": "invalid_input",
                "detail": expected_detail,
                "attr": f"inputs__{key}",
            }, f"Did not get error for {key}, got {res.json()}"
            assert res.status_code == status.HTTP_400_BAD_REQUEST, res.json()

    def test_validates_input_schema(self, *args):
        payload = {
            "name": "Fetch URL",
            "hog": "fetch(inputs.url);",
            "inputs_schema": [
                {"key": "not-a-key", "type": "not-valid", "label": "Webhook URL"},
            ],
            "type": "destination",
        }
        # Check required
        res = self.client.post(f"/api/projects/{self.team.id}/hog_functions/", data={**payload})
        assert res.status_code == status.HTTP_400_BAD_REQUEST

        assert res.json() == {
            "type": "validation_error",
            "code": "invalid_choice",
            "detail": '"not-valid" is not a valid choice.',
            "attr": "inputs_schema__0__type",
        }

    @parameterized.expand(
        [
            (
                "string",
                {"key": "url", "type": "string", "label": "Webhook URL", "secret": True, "required": True},
                "I AM SECRET",
                {
                    "bytecode": ["_H", 1, 32, "I AM SECRET"],
                    "bytecode_contract": RUNTIME_CONTRACT,
                    "value": "I AM SECRET",
                    "order": 0,
                },
                "gAAAAABlkgC8AAAAAAAAAAAAAAAAAAAAAKvzDjuLG689YjjVhmmbXAtZSRoucXuT8VtokVrCotIx3ttPcVufoVt76dyr2phbuotMldKMVv_Y6uzMDZFjX1VQVJqL13wH-WALMn9obfpLYD_WWOUdMA6VurFg1Txdova1LGOzaeT-wm3rcdlM5mFI--I0NEHhfTCSP2c0mY9mHSdrOKj0biqX7SIAB_Zn7We1Xyp-msWTqSs1OYnnXHHg6kcpmjm2slU2WVlR5AJ_",
                {"secret": True},
                [],
            ),
            (
                "dictionary_paired_with_plain_dictionary",
                {
                    "key": "secret_headers",
                    "type": "dictionary",
                    "label": "Secret headers",
                    "secret": True,
                    "required": False,
                    "templating": False,
                },
                {"Authorization": "Bearer I AM SECRET"},
                {"value": {"Authorization": "Bearer I AM SECRET"}, "order": 0},
                None,
                {"secret": True, "value": {"Authorization": "********"}},
                [{"key": "headers", "type": "dictionary", "label": "Headers", "required": False}],
            ),
            (
                "dictionary_without_plain_pair",
                {
                    "key": "account_lookup",
                    "type": "dictionary",
                    "label": "Account lookup",
                    "secret": True,
                    "required": False,
                    "templating": False,
                },
                {"I AM SECRET": "account-1"},
                {"value": {"I AM SECRET": "account-1"}, "order": 0},
                None,
                {"secret": True},
                [],
            ),
        ]
    )
    def test_secret_inputs_not_returned(
        self,
        _name,
        schema,
        secret_value,
        expected_encrypted_input,
        expected_ciphertext,
        expected_masked,
        other_schemas,
        *args,
    ):
        payload = {
            "name": "Fetch URL",
            "hog": "fetch(inputs.url);",
            "inputs_schema": [schema, *other_schemas],
            "inputs": {schema["key"]: {"value": secret_value}},
            "type": "destination",
        }
        unset_inputs = {other["key"]: None for other in other_schemas}
        expectation = {schema["key"]: expected_masked, **unset_inputs}
        # Fernet encryption is deterministic, but has a temporal component and utilizes os.urandom() for the IV
        with time_machine.travel("2024-01-01T00:01:00Z", tick=False):
            with patch("os.urandom", return_value=b"\x00" * 16):
                res = self.client.post(f"/api/projects/{self.team.id}/hog_functions/", data={**payload})
        assert res.status_code == status.HTTP_201_CREATED, res.json()
        assert res.json()["inputs"] == expectation
        res = self.client.get(f"/api/projects/{self.team.id}/hog_functions/{res.json()['id']}")
        assert res.json()["inputs"] == expectation
        assert "I AM SECRET" not in res.content.decode()

        # Finally check the DB has the real value
        obj = HogFunction.objects.get(id=res.json()["id"])
        assert obj.inputs == unset_inputs
        assert obj.encrypted_inputs == {schema["key"]: expected_encrypted_input}

        raw_encrypted_inputs = get_db_field_value("encrypted_inputs", obj.id)
        assert "I AM SECRET" not in raw_encrypted_inputs
        if expected_ciphertext is not None:
            assert raw_encrypted_inputs == expected_ciphertext

    def test_masked_secrets_lists_only_functions_storing_the_mask(self, *args):
        secret_schema = [{"key": "api_key", "type": "string", "label": "API key", "secret": True, "required": True}]
        healthy = HogFunction.objects.create(
            team=self.team,
            name="Healthy",
            type="destination",
            enabled=True,
            inputs_schema=secret_schema,
            encrypted_inputs={"api_key": {"value": "I AM SECRET", "order": 0}},
        )
        poisoned = HogFunction.objects.create(
            team=self.team,
            name="Poisoned",
            type="destination",
            enabled=True,
            inputs_schema=secret_schema,
            encrypted_inputs={"api_key": {"value": "********", "order": 0}},
        )
        poisoned_draft = HogFunction.objects.create(
            team=self.team,
            name="Poisoned draft",
            type="destination",
            enabled=False,
            inputs_schema=secret_schema,
            encrypted_inputs={"api_key": {"value": "I AM SECRET", "order": 0}},
            draft_encrypted_inputs={"api_key": {"value": "********", "order": 0}},
        )

        response = self.client.get(f"/api/projects/{self.team.id}/hog_functions/masked_secrets/")
        assert response.status_code == status.HTTP_200_OK, response.json()

        results = {row["id"]: row for row in response.json()}
        assert set(results) == {str(poisoned.id), str(poisoned_draft.id)}
        assert str(healthy.id) not in results

        assert results[str(poisoned.id)]["input_keys"] == ["api_key"]
        assert results[str(poisoned.id)]["draft_input_keys"] == []
        assert results[str(poisoned.id)]["enabled"] is True
        assert results[str(poisoned_draft.id)]["input_keys"] == []
        assert results[str(poisoned_draft.id)]["draft_input_keys"] == ["api_key"]

        # The response is read by an incident banner in the browser, so it must carry keys only.
        assert "I AM SECRET" not in response.content.decode()

    def test_secret_inputs_not_updated_if_not_changed(self, *args):
        payload = {
            "type": "destination",
            "name": "Fetch URL",
            "hog": "fetch(inputs.url);",
            "inputs_schema": [
                {"key": "secret1", "type": "string", "label": "Secret 1", "secret": True, "required": True},
                {"key": "secret2", "type": "string", "label": "Secret 2", "secret": True, "required": False},
            ],
            "inputs": {
                "secret1": {
                    "value": "I AM SECRET",
                },
            },
        }
        res = self.client.post(f"/api/projects/{self.team.id}/hog_functions/", data={**payload})
        assert res.json()["inputs"] == {"secret1": {"secret": True}}, res.json()
        res = self.client.patch(
            f"/api/projects/{self.team.id}/hog_functions/{res.json()['id']}",
            data={
                "inputs": {
                    "secret1": {
                        "secret": True,
                    },
                    "secret2": {
                        "value": "I AM ALSO SECRET",
                    },
                },
            },
        )
        assert res.json()["inputs"] == {"secret1": {"secret": True}, "secret2": {"secret": True}}, res.json()

        # Finally check the DB has the real value
        obj = HogFunction.objects.get(id=res.json()["id"])
        assert obj.encrypted_inputs["secret1"]["value"] == "I AM SECRET"
        assert obj.encrypted_inputs["secret2"]["value"] == "I AM ALSO SECRET"

    def test_secret_input_turned_public_keeps_a_new_value(self, *args):
        payload = {
            "type": "destination",
            "name": "Fetch URL",
            "hog": "fetch(inputs.url);",
            "inputs_schema": [{"key": "token", "type": "string", "label": "Token", "secret": True, "required": True}],
            "inputs": {"token": {"value": "I AM SECRET"}},
        }
        res = self.client.post(f"/api/projects/{self.team.id}/hog_functions/", data=payload)
        function_id = res.json()["id"]

        res = self.client.patch(
            f"/api/projects/{self.team.id}/hog_functions/{function_id}",
            data={
                "inputs_schema": [{"key": "token", "type": "string", "label": "Token", "required": True}],
                "inputs": {"token": {"value": "I AM PUBLIC NOW"}},
            },
        )

        assert res.status_code == status.HTTP_200_OK, res.json()
        assert res.json()["inputs"]["token"]["value"] == "I AM PUBLIC NOW"
        obj = HogFunction.objects.get(id=function_id)
        assert (obj.inputs or {})["token"]["value"] == "I AM PUBLIC NOW"
        assert (obj.encrypted_inputs or {}) == {}

    @parameterized.expand(
        [("disable", {"enabled": False}), ("delete", {"deleted": True}), ("rename", {"name": "Renamed"})]
    )
    def test_stored_duplicate_input_keys_do_not_block_updates(self, _name: str, payload: dict) -> None:
        function = HogFunction.objects.create(
            team=self.team,
            name="Legacy duplicates",
            type="destination",
            enabled=True,
            hog="print(inputs.message)",
            inputs_schema=[{"key": "message", "type": "string"}, {"key": "message", "type": "string"}],
            inputs={"message": {"value": "hello"}},
        )

        res = self.client.patch(f"/api/projects/{self.team.id}/hog_functions/{function.id}", data=payload)

        assert res.status_code == status.HTTP_200_OK, res.json()

    @parameterized.expand(
        [
            ("resend_stored_mapping", [], False, status.HTTP_200_OK),
            ("add_duplicate_to_mapping", [{"key": "added", "type": "string"}] * 2, False, status.HTTP_400_BAD_REQUEST),
            ("add_third_copy", [{"key": "click_id", "type": "string"}], False, status.HTTP_400_BAD_REQUEST),
            ("new_mapping_repeats_key", [], True, status.HTTP_400_BAD_REQUEST),
            ("new_mapping_in_the_stored_position", [], "replace", status.HTTP_400_BAD_REQUEST),
        ]
    )
    def test_stored_duplicate_mapping_keys_do_not_block_full_saves(
        self, _name: str, extra_schema: list[dict], add_mapping: bool | str, expected_status: int
    ) -> None:
        mapping = {
            "name": "Signed up",
            "inputs_schema": [{"key": "click_id", "type": "string"}, {"key": "click_id", "type": "string"}],
            "inputs": {"click_id": {"value": "{event.properties.click_id}"}},
        }
        function = HogFunction.objects.create(
            team=self.team,
            name="Legacy mapping duplicates",
            type="destination",
            hog="print(inputs.click_id)",
            inputs_schema=[],
            inputs={},
            mappings=[mapping],
        )

        res = self.client.patch(
            f"/api/projects/{self.team.id}/hog_functions/{function.id}",
            data={
                "name": "Renamed",
                "mappings": (
                    [{**mapping, "name": "Logged in"}]
                    if add_mapping == "replace"
                    else [
                        {**mapping, "inputs_schema": [*mapping["inputs_schema"], *extra_schema]},
                        *([{**mapping, "name": "Logged in"}] if add_mapping else []),
                    ]
                ),
            },
        )

        assert res.status_code == expected_status, res.json()
        if expected_status == status.HTTP_400_BAD_REQUEST:
            assert res.json()["attr"] == f"mappings__{1 if add_mapping is True else 0}__inputs_schema"

    @parameterized.expand(
        [
            ("clean", ["message"], ["added", "added"]),
            ("already_duplicated", ["message", "message"], ["added", "added"]),
            ("third_copy", ["message", "message"], ["message"]),
        ]
    )
    def test_newly_duplicated_input_key_is_rejected(
        self, _name: str, stored_keys: list[str], added_keys: list[str]
    ) -> None:
        function = HogFunction.objects.create(
            team=self.team,
            name="Legacy duplicates",
            type="destination",
            hog="print(inputs.message)",
            inputs_schema=[{"key": key, "type": "string"} for key in stored_keys],
            inputs={"message": {"value": "hello"}},
        )

        res = self.client.patch(
            f"/api/projects/{self.team.id}/hog_functions/{function.id}",
            data={
                "inputs_schema": [
                    *({"key": key, "type": "string"} for key in [*stored_keys, *added_keys]),
                ]
            },
        )

        assert res.status_code == status.HTTP_400_BAD_REQUEST, res.json()
        assert res.json()["detail"] == "Each input key must be unique. Remove duplicate keys."

    @parameterized.expand(
        [("rename", {"name": "Renamed"}), ("disable", {"enabled": False}), ("delete", {"deleted": True})]
    )
    def test_stored_secret_mapping_does_not_block_updates(self, _name: str, payload: dict) -> None:
        mappings = [
            {
                "name": "Secret mapping",
                "inputs_schema": [{"key": "token", "type": "string", "label": "Token", "secret": True}],
                "inputs": {"token": {"value": "legacy-plaintext-value"}},
                "filters": {"events": [{"id": "$pageview", "name": "$pageview", "type": "events", "order": 0}]},
            }
        ]
        function = HogFunction.objects.create(
            team=self.team,
            name="Legacy secret mapping",
            type="destination",
            enabled=True,
            hog="print(inputs.token)",
            inputs_schema=[],
            mappings=mappings,
        )

        res = self.client.patch(
            f"/api/projects/{self.team.id}/hog_functions/{function.id}",
            data={"mappings": mappings},
        )
        assert res.status_code == status.HTTP_400_BAD_REQUEST, res.json()

        res = self.client.patch(
            f"/api/projects/{self.team.id}/hog_functions/{function.id}",
            data=payload,
        )

        assert res.status_code == status.HTTP_200_OK, res.json()

    def test_secret_inputs_updated_if_changed(self, *args):
        payload = {
            "type": "destination",
            "name": "Fetch URL",
            "hog": "fetch(inputs.url);",
            "inputs_schema": [
                {"key": "secret1", "type": "string", "label": "Secret 1", "secret": True, "required": True},
                {"key": "secret2", "type": "string", "label": "Secret 2", "secret": True, "required": False},
            ],
            "inputs": {
                "secret1": {
                    "value": "I AM SECRET",
                },
            },
        }
        res = self.client.post(f"/api/projects/{self.team.id}/hog_functions/", data={**payload})
        id = res.json()["id"]
        assert res.json().get("inputs") == {"secret1": {"secret": True}}, res.json()
        res = self.client.patch(
            f"/api/projects/{self.team.id}/hog_functions/{res.json()['id']}",
            data={
                "inputs": {
                    "secret1": {
                        "value": "I AM CHANGED",
                    },
                    "secret2": {
                        "value": "I AM ALSO SECRET",
                    },
                },
            },
        )
        assert res.json().get("inputs") == {"secret1": {"secret": True}, "secret2": {"secret": True}}, res.json()

        # Finally check the DB has the real value
        obj = HogFunction.objects.get(id=res.json()["id"])
        assert obj.encrypted_inputs["secret1"]["value"] == "I AM CHANGED"
        assert obj.encrypted_inputs["secret2"]["value"] == "I AM ALSO SECRET"

        # changes to encrypted inputs aren't persisted
        expected_activities = [
            {
                "activity": "updated",
                "created_at": ANY,
                "detail": {
                    "changes": [
                        {
                            "action": "changed",
                            "after": "masked",
                            "before": "masked",
                            "field": "encrypted_inputs",
                            "type": "HogFunction",
                        }
                    ],
                    "name": "Fetch URL",
                    "short_id": None,
                    "trigger": None,
                    "type": "destination",
                },
                "item_id": id,
                "scope": "HogFunction",
                "user": {
                    "email": "user1@posthog.com",
                    "first_name": "",
                },
            },
            {
                "activity": "created",
                "created_at": ANY,
                "detail": {
                    "name": "Fetch URL",
                    "changes": None,
                    "short_id": None,
                    "trigger": None,
                    "type": "destination",
                },
                "item_id": id,
                "scope": "HogFunction",
                "user": {
                    "email": "user1@posthog.com",
                    "first_name": "",
                },
            },
        ]
        actual_activities = self._get_function_activity(id)
        filtered_actual_activities = [
            self._filter_expected_keys(actual_activity, expected_activity)
            for actual_activity, expected_activity in zip(actual_activities, expected_activities)
        ]
        assert filtered_actual_activities == expected_activities

    def test_generates_hog_bytecode(self, *args):
        response = self.client.post(
            f"/api/projects/{self.team.id}/hog_functions/",
            data={
                **EXAMPLE_FULL,
                "hog": "let i := 0;\nwhile(i < 3) {\n  i := i + 1;\n  fetch(inputs.url, {\n    'headers': {\n      'x-count': f'{i}'\n    },\n    'body': inputs.payload,\n    'method': inputs.method\n  });\n}",
            },
        )
        # JSON loads for one line comparison
        assert response.json()["bytecode"] == json.loads(
            f'["_H", {HOGQL_BYTECODE_VERSION}, 33, 0, 33, 3, 36, 0, 15, 40, 45, 33, 1, 36, 0, 6, 37, 0, 32, "url", 32, "inputs", 1, 2, 32, "headers", 32, "x-count", 36, 0, 42, 1, 32, "body", 32, "payload", 32, "inputs", 1, 2, 32, "method", 32, "method", 32, "inputs", 1, 2, 42, 3, 2, "fetch", 2, 35, 39, -52, 35]'
        ), response.json()

    def test_generates_inputs_bytecode(self, *args):
        response = self.client.post(f"/api/projects/{self.team.id}/hog_functions/", data=EXAMPLE_FULL)
        assert response.status_code == status.HTTP_201_CREATED, response.json()
        assert response.json()["inputs"] == {
            "url": {
                "value": "http://localhost:2080/0e02d917-563f-4050-9725-aad881b69937",
                "bytecode": [
                    "_H",
                    HOGQL_BYTECODE_VERSION,
                    32,
                    "http://localhost:2080/0e02d917-563f-4050-9725-aad881b69937",
                ],
                "bytecode_contract": RUNTIME_CONTRACT,
                "order": 0,
            },
            "payload": {
                "value": {
                    "event": "{event}",
                    "groups": "{groups}",
                    "nested": {"foo": "{event.url}"},
                    "person": "{person}",
                    "event_url": "{f'{event.url}-test'}",
                },
                "order": 1,
                "bytecode": {
                    "event": ["_H", HOGQL_BYTECODE_VERSION, 32, "event", 1, 1],
                    "groups": ["_H", HOGQL_BYTECODE_VERSION, 32, "groups", 1, 1],
                    "nested": {"foo": ["_H", HOGQL_BYTECODE_VERSION, 32, "url", 32, "event", 1, 2]},
                    "person": ["_H", HOGQL_BYTECODE_VERSION, 32, "person", 1, 1],
                    "event_url": [
                        "_H",
                        HOGQL_BYTECODE_VERSION,
                        32,
                        "url",
                        32,
                        "event",
                        1,
                        2,
                        32,
                        "-test",
                        2,
                        "concat",
                        2,
                    ],
                },
                "bytecode_contract": RUNTIME_CONTRACT,
            },
            "method": {"value": "POST", "order": 2},
            "headers": {
                "value": {"version": "v={event.properties.$lib_version}"},
                "bytecode": {
                    "version": [
                        "_H",
                        HOGQL_BYTECODE_VERSION,
                        32,
                        "v=",
                        32,
                        "$lib_version",
                        32,
                        "properties",
                        32,
                        "event",
                        1,
                        3,
                        2,
                        "concat",
                        2,
                    ]
                },
                "bytecode_contract": RUNTIME_CONTRACT,
                "order": 3,
            },
        }

    @parameterized.expand([("actions", str), ("events", str), ("actions", float)])
    @patch(
        "products.access_control.backend.facade.user_access_control.UserAccessControl.access_controls_supported", True
    )
    def test_filter_action_needs_viewer_access_unless_already_used(self, filter_list: str, id_type: type):
        action = create_action(
            team=self.team, name="restricted", steps_json=[{"event": "$pageview"}], created_by=self.user
        )
        AccessControl.objects.create(team=self.team, resource="action", resource_id=str(action.id), access_level="none")
        filters = {filter_list: [{"id": id_type(action.id), "name": "restricted", "type": "actions", "order": 0}]}
        stored = self.client.post(
            f"/api/projects/{self.team.id}/hog_functions/", data={**EXAMPLE_FULL, "filters": filters}
        )
        assert stored.status_code == status.HTTP_201_CREATED, stored.json()
        self.client.force_login(self._create_user("destination-member@example.com"))

        created = self.client.post(
            f"/api/projects/{self.team.id}/hog_functions/", data={**EXAMPLE_FULL, "filters": filters}
        )
        edited = self.client.patch(
            f"/api/projects/{self.team.id}/hog_functions/{stored.json()['id']}/",
            data={"name": "Renamed", "filters": filters},
        )

        assert created.status_code == status.HTTP_400_BAD_REQUEST, created.json()
        assert HogFunction.objects.filter(team=self.team).count() == 1
        assert edited.status_code == status.HTTP_200_OK, edited.json()

    def test_generates_filters_bytecode(self, *args):
        action = create_action(
            team=self.team,
            name="test action",
            steps_json=[{"event": "$pageview", "url": "docs", "url_matching": "contains"}],
        )

        self.team.test_account_filters = [
            {
                "key": "email",
                "value": "@posthog.com",
                "operator": "not_icontains",
                "type": "person",
            }
        ]
        self.team.save()
        response = self.client.post(
            f"/api/projects/{self.team.id}/hog_functions/",
            data={
                **EXAMPLE_FULL,
                "filters": {
                    "events": [{"id": "$pageview", "name": "$pageview", "type": "events", "order": 0}],
                    "actions": [{"id": f"{action.id}", "name": "Test Action", "type": "actions", "order": 1}],
                    "filter_test_accounts": True,
                },
            },
        )
        assert response.status_code == status.HTTP_201_CREATED, response.json()

        assert response.json()["filters"] == {
            "source": "events",
            "events": [{"id": "$pageview", "name": "$pageview", "type": "events", "order": 0}],
            "actions": [{"id": f"{action.id}", "name": "Test Action", "type": "actions", "order": 1}],
            "filter_test_accounts": True,
            "bytecode": [
                "_H",
                HOGQL_BYTECODE_VERSION,
                32,
                "%@posthog.com%",
                32,
                "email",
                32,
                "properties",
                32,
                "person",
                1,
                3,
                2,
                "toString",
                1,
                20,
                32,
                "$pageview",
                32,
                "event",
                1,
                1,
                11,
                32,
                "$pageview",
                32,
                "event",
                1,
                1,
                11,
                32,
                "%docs%",
                32,
                "$current_url",
                32,
                "properties",
                1,
                2,
                17,
                3,
                2,
                4,
                2,
                3,
                2,
            ],
            "bytecode_contract": RUNTIME_CONTRACT,
        }

    def test_saves_masking_config(self, *args):
        response = self.client.post(
            f"/api/projects/{self.team.id}/hog_functions/",
            data={
                **EXAMPLE_FULL,
                "masking": {"ttl": 60, "threshold": 20, "hash": "{person.properties.email}"},
            },
        )
        assert response.status_code == status.HTTP_201_CREATED, response.json()
        assert response.json()["masking"] == {
            "ttl": 60,
            "threshold": 20,
            "hash": "{person.properties.email}",
            "bytecode": ["_H", HOGQL_BYTECODE_VERSION, 32, "email", 32, "properties", 32, "person", 1, 3],
        }

    @parameterized.expand(
        [
            ("missing_ttl", {"threshold": 20, "hash": "{person.properties.email}"}, "ttl"),
            ("missing_hash", {"ttl": 60, "threshold": 20}, "hash"),
        ]
    )
    def test_patch_rejects_incomplete_masking_config(self, _name, masking, missing_field):
        created = self.client.post(f"/api/projects/{self.team.id}/hog_functions/", data=EXAMPLE_FULL)
        assert created.status_code == status.HTTP_201_CREATED, created.json()

        response = self.client.patch(
            f"/api/projects/{self.team.id}/hog_functions/{created.json()['id']}/",
            data={"masking": masking},
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        assert response.json()["attr"] == f"masking__{missing_field}"
        assert HogFunction.objects.get(id=created.json()["id"]).masking is None

    @patch("posthog.permissions.posthoganalytics.feature_enabled", return_value=True)
    def test_loads_status_when_enabled_and_available(self, *args):
        with patch("posthog.plugins.plugin_server_api.internal_requests.get") as mock_get:
            mock_get.return_value.status_code = status.HTTP_200_OK
            mock_get.return_value.json.return_value = {
                "state": 1,
                "tokens": 0,
            }

            response = self.client.post(
                f"/api/projects/{self.team.id}/hog_functions/",
                data=EXAMPLE_FULL,
            )
            assert response.status_code == status.HTTP_201_CREATED, response.json()

            response = self.client.get(f"/api/projects/{self.team.id}/hog_functions/{response.json()['id']}")
            assert response.json()["status"] == {
                "state": 1,
                "tokens": 0,
            }

    def test_does_not_crash_when_status_not_available(self, *args):
        with patch("posthog.plugins.plugin_server_api.internal_requests.get") as mock_get:
            # Mock the api actually throwing fully
            mock_get.side_effect = lambda x: Exception("oh no")

            response = self.client.post(
                f"/api/projects/{self.team.id}/hog_functions/",
                data=EXAMPLE_FULL,
            )
            assert response.status_code == status.HTTP_201_CREATED, response.json()
            response = self.client.get(f"/api/projects/{self.team.id}/hog_functions/{response.json()['id']}")
            assert response.json()["status"] == DEFAULT_STATE

    def test_patches_status_on_enabled_update(self, *args):
        internal_api_secret = "test-internal-secret"
        internal_api_headers = {"x-internal-api-secret": internal_api_secret}
        with patch("posthog.plugins.plugin_server_api.internal_requests.get") as mock_get:
            with patch("posthog.plugins.plugin_server_api.internal_requests.patch") as mock_patch:
                with patch("posthog.plugins.plugin_server_api.INTERNAL_API_SECRET", internal_api_secret):
                    mock_get.return_value.status_code = status.HTTP_200_OK
                    mock_get.return_value.json.return_value = {
                        "state": HogFunctionState.DISABLED.value,
                        "tokens": 0,
                    }

                    response = self.client.post(
                        f"/api/projects/{self.team.id}/hog_functions/",
                        data={
                            **EXAMPLE_FULL,
                            "name": "Fetch URL",
                        },
                    )
                    id = response.json()["id"]

                    assert response.json()["status"]["state"] == HogFunctionState.DISABLED.value

                    self.client.patch(
                        f"/api/projects/{self.team.id}/hog_functions/{response.json()['id']}/",
                        data={"enabled": False},
                    )

                    assert mock_patch.call_count == 0

                    self.client.patch(
                        f"/api/projects/{self.team.id}/hog_functions/{response.json()['id']}/",
                        data={"enabled": True},
                    )

                    assert mock_patch.call_count == 1
                    mock_patch.assert_called_once_with(
                        f"http://localhost:6738/api/projects/{self.team.id}/hog_functions/{response.json()['id']}/status",
                        headers=internal_api_headers,
                        json={"state": 2},
                    )

        expected_activities = [
            {
                "activity": "updated",
                "created_at": ANY,
                "detail": {
                    "name": "Fetch URL",
                    "changes": [
                        {
                            "action": "changed",
                            "after": True,
                            "before": False,
                            "field": "enabled",
                            "type": "HogFunction",
                        }
                    ],
                    "short_id": None,
                    "trigger": None,
                    "type": "destination",
                },
                "item_id": id,
                "scope": "HogFunction",
                "user": {
                    "email": "user1@posthog.com",
                    "first_name": "",
                },
            },
            {
                "activity": "updated",
                "created_at": ANY,
                "detail": {
                    "name": "Fetch URL",
                    "changes": [
                        {
                            "action": "changed",
                            "after": False,
                            "before": True,
                            "field": "enabled",
                            "type": "HogFunction",
                        }
                    ],
                    "short_id": None,
                    "trigger": None,
                    "type": "destination",
                },
                "item_id": id,
                "scope": "HogFunction",
                "user": {
                    "email": "user1@posthog.com",
                    "first_name": "",
                },
            },
            {
                "activity": "created",
                "created_at": ANY,
                "detail": {
                    "name": "Fetch URL",
                    "changes": None,
                    "short_id": None,
                    "trigger": None,
                    "type": "destination",
                },
                "item_id": id,
                "scope": "HogFunction",
                "user": {
                    "email": "user1@posthog.com",
                    "first_name": "",
                },
            },
        ]
        actual_activities = self._get_function_activity(id)
        filtered_actual_activities = [
            self._filter_expected_keys(actual_activity, expected_activity)
            for actual_activity, expected_activity in zip(actual_activities, expected_activities)
        ]
        assert filtered_actual_activities == expected_activities

    def test_list_with_filters_filter(self, *args):
        action1 = create_action(
            team=self.team,
            name="test action",
            steps_json=[{"event": "$pageview", "url": "docs", "url_matching": "contains"}],
        )

        action2 = create_action(
            team=self.team,
            name="test action",
            steps_json=[{"event": "$pageview", "url": "docs", "url_matching": "contains"}],
        )

        self.team.test_account_filters = [
            {
                "key": "email",
                "value": "@posthog.com",
                "operator": "not_icontains",
                "type": "person",
            }
        ]
        self.team.save()
        response = self.client.post(
            f"/api/projects/{self.team.id}/hog_functions/",
            data={
                **EXAMPLE_FULL,
                "filters": {
                    "events": [{"id": "$pageview", "name": "$pageview", "type": "events", "order": 0}],
                    "actions": [
                        {"id": f"{action1.id}", "name": "Test Action", "type": "actions", "order": 1},
                        {"id": f"{action2.id}", "name": "Test Action 2", "type": "actions", "order": 1},
                    ],
                    "filter_test_accounts": True,
                },
            },
        )
        assert response.status_code == status.HTTP_201_CREATED, response.json()

        filters: Any = {"filter_test_accounts": True}
        response = self.client.get(f"/api/projects/{self.team.id}/hog_functions/?filters={json.dumps(filters)}")
        assert len(response.json()["results"]) == 1

        filters = {"filter_test_accounts": False}
        response = self.client.get(f"/api/projects/{self.team.id}/hog_functions/?filters={json.dumps(filters)}")
        assert len(response.json()["results"]) == 0

        filters = {"actions": [{"id": f"other"}]}
        response = self.client.get(f"/api/projects/{self.team.id}/hog_functions/?filters={json.dumps(filters)}")
        assert len(response.json()["results"]) == 0

        filters = {"actions": [{"id": f"{action1.id}"}]}
        response = self.client.get(f"/api/projects/{self.team.id}/hog_functions/?filters={json.dumps(filters)}")
        assert len(response.json()["results"]) == 1

        filters = {"actions": [{"id": f"{action2.id}"}]}
        response = self.client.get(f"/api/projects/{self.team.id}/hog_functions/?filters={json.dumps(filters)}")
        assert len(response.json()["results"]) == 1

    def test_list_with_filter_groups_filter(self, *args):
        action1 = create_action(
            team=self.team,
            name="test action",
            steps_json=[{"event": "$pageview", "url": "docs", "url_matching": "contains"}],
        )

        response = self.client.post(
            f"/api/projects/{self.team.id}/hog_functions/",
            data={
                **EXAMPLE_FULL,
                "filters": {"events": [{"id": "$pageview", "name": "$pageview", "type": "events", "order": 0}]},
            },
        )
        hog_function_id_1 = response.json()["id"]
        assert response.status_code == status.HTTP_201_CREATED, response.json()
        response = self.client.post(
            f"/api/projects/{self.team.id}/hog_functions/",
            data={
                **EXAMPLE_FULL,
                "filters": {
                    "actions": [{"id": f"{action1.id}", "name": "Test Action", "type": "actions", "order": 1}],
                },
            },
        )
        hog_function_id_2 = response.json()["id"]
        assert response.status_code == status.HTTP_201_CREATED, response.json()

        filter_groups: Any = [{"events": [{"id": "$pageview", "type": "events"}]}]
        response = self.client.get(
            f"/api/projects/{self.team.id}/hog_functions/?filter_groups={json.dumps(filter_groups)}"
        )
        assert len(response.json()["results"]) == 1
        assert response.json()["results"][0]["id"] == hog_function_id_1

        filter_groups = [{"actions": [{"id": f"{action1.id}", "type": "actions"}]}]
        response = self.client.get(
            f"/api/projects/{self.team.id}/hog_functions/?filter_groups={json.dumps(filter_groups)}"
        )
        assert len(response.json()["results"]) == 1
        assert response.json()["results"][0]["id"] == hog_function_id_2

        filter_groups = [
            {"actions": [{"id": f"{action1.id}", "type": "actions"}]},
            {"events": [{"id": "$pageview", "type": "events"}]},
        ]
        response = self.client.get(
            f"/api/projects/{self.team.id}/hog_functions/?filter_groups={json.dumps(filter_groups)}"
        )
        assert len(response.json()["results"]) == 2

    def test_list_with_type_filter(self, *args):
        response_destination = self.client.post(
            f"/api/projects/{self.team.id}/hog_functions/",
            data={
                **EXAMPLE_FULL,
                "filters": {
                    "events": [{"id": "$pageview", "name": "$pageview", "type": "events", "order": 0}],
                },
            },
        )

        destination_id = response_destination.json()["id"]

        response_transform = self.client.post(
            f"/api/projects/{self.team.id}/hog_functions/",
            data={
                "name": "HogTransform",
                "hog": "return event",
                "type": "transformation",
                "template_id": "template-geoip",
                "enabled": True,
            },
        )

        assert response_transform.status_code == status.HTTP_201_CREATED, response_transform.json()

        transformation_id = response_transform.json()["id"]

        response = self.client.get(f"/api/projects/{self.team.id}/hog_functions/")
        assert len(response.json()["results"]) == 2

        response = self.client.get(f"/api/projects/{self.team.id}/hog_functions/?type=destination")
        assert len(response.json()["results"]) == 1
        assert response.json()["results"][0]["id"] == destination_id

        response = self.client.get(f"/api/projects/{self.team.id}/hog_functions/?type=transformation")
        assert len(response.json()["results"]) == 1
        assert response.json()["results"][0]["id"] == transformation_id

        response = self.client.get(f"/api/projects/{self.team.id}/hog_functions/?type=destination,site_app")
        assert len(response.json()["results"]) == 1
        assert response.json()["results"][0]["id"] == destination_id

        response = self.client.get(f"/api/projects/{self.team.id}/hog_functions/?type=destination,transformation")
        assert len(response.json()["results"]) == 2

    def test_warehouse_source_webhook_excluded(self, *args):
        destination = self.client.post(
            f"/api/projects/{self.team.id}/hog_functions/",
            data={**EXAMPLE_FULL},
        )
        assert destination.status_code == status.HTTP_201_CREATED

        webhook_func = HogFunction.objects.create(
            team=self.team,
            name="Webhook Source",
            type="warehouse_source_webhook",
            hog="return event",
        )

        # List should not include warehouse_source_webhook functions
        response = self.client.get(f"/api/projects/{self.team.id}/hog_functions/")
        ids = [r["id"] for r in response.json()["results"]]
        assert str(webhook_func.id) not in ids
        assert len(response.json()["results"]) == 1

        # Detail should return 404
        response = self.client.get(f"/api/projects/{self.team.id}/hog_functions/{webhook_func.id}/")
        assert response.status_code == status.HTTP_404_NOT_FOUND

    def test_list_with_enabled_filter(self, *args):
        response_destination = self.client.post(
            f"/api/projects/{self.team.id}/hog_functions/",
            data={
                **EXAMPLE_FULL,
                "filters": {
                    "events": [{"id": "$pageview", "name": "$pageview", "type": "events", "order": 0}],
                },
            },
        )

        destination_id = response_destination.json()["id"]

        response_transform = self.client.post(
            f"/api/projects/{self.team.id}/hog_functions/",
            data={
                "name": "HogTransform",
                "hog": "return event",
                "type": "transformation",
                "template_id": "template-geoip",
                "enabled": False,
            },
        )

        transformation_id = response_transform.json()["id"]

        response = self.client.get(f"/api/projects/{self.team.id}/hog_functions/")
        assert len(response.json()["results"]) == 2

        response = self.client.get(f"/api/projects/{self.team.id}/hog_functions/?enabled=true")

        assert len(response.json()["results"]) == 1
        assert response.json()["results"][0]["id"] == destination_id

        response = self.client.get(f"/api/projects/{self.team.id}/hog_functions/?enabled=false")
        assert len(response.json()["results"]) == 1
        assert response.json()["results"][0]["id"] == transformation_id

        response = self.client.get(f"/api/projects/{self.team.id}/hog_functions/?enabled=true,false")
        assert len(response.json()["results"]) == 2

    def test_a_materialized_view_destination_with_only_the_picker_placeholder(self):
        # The filters serializer drops the "Select a table" placeholder, so a placeholder-only list
        # arrives non-empty and leaves empty. The consumer reads an empty list as "every view", so
        # this has to be rejected rather than silently subscribing to all of them.
        response = self.client.post(
            f"/api/projects/{self.team.id}/hog_functions/",
            data={
                "type": "destination",
                "name": "Fetch URL",
                "hog": "fetch(inputs.url);",
                "enabled": True,
                "inputs": {},
                "filters": {"source": "data-warehouse-view", "data_warehouse": [{"name": "Select a table"}]},
            },
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()

    def test_a_materialized_view_destination_with_a_placeholder_entry_carrying_a_table_name(self):
        # An entry can carry both the picker's placeholder name and a table_name (e.g. a picker that
        # never overwrote its default label). The filters serializer strips it purely by name, so
        # counting it as a real selection here would let it through and then land as `[]`.
        response = self.client.post(
            f"/api/projects/{self.team.id}/hog_functions/",
            data={
                "type": "destination",
                "name": "Fetch URL",
                "hog": "fetch(inputs.url);",
                "enabled": True,
                "inputs": {},
                "filters": {
                    "source": "data-warehouse-view",
                    "data_warehouse": [{"name": "Select a table", "table_name": "daily_revenue"}],
                },
            },
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()

    @parameterized.expand(
        [
            ("data-warehouse-table", status.HTTP_201_CREATED),
            ("data-warehouse-view", status.HTTP_400_BAD_REQUEST),
        ]
    )
    def test_a_warehouse_source_without_a_table_selection(self, source, expected_status):
        # An empty list still means "every table" for warehouse tables, because destinations were
        # saved that way before the consumer matched on the selection. Materialized views are newer
        # and have no such history, so a missing selection is rejected instead of firing on everything.
        response = self.client.post(
            f"/api/projects/{self.team.id}/hog_functions/",
            data={
                "type": "destination",
                "name": "Fetch URL",
                "hog": "fetch(inputs.url);",
                "enabled": True,
                "inputs": {},
                "filters": {"source": source},
            },
        )
        assert response.status_code == expected_status, response.json()

    def test_a_materialized_view_destination_with_a_view_selected(self):
        response = self.client.post(
            f"/api/projects/{self.team.id}/hog_functions/",
            data={
                "type": "destination",
                "name": "Fetch URL",
                "hog": "fetch(inputs.url);",
                "enabled": True,
                "inputs": {},
                "filters": {"source": "data-warehouse-view", "data_warehouse": [{"table_name": "daily_revenue"}]},
            },
        )
        assert response.status_code == status.HTTP_201_CREATED, response.json()
        assert response.json()["filters"]["source"] == "data-warehouse-view"

    @patch("products.cdp.backend.site_functions.transpile", side_effect=mock_transpile)
    def test_create_hog_function_with_site_app_type(self, mock_transpile_fn):
        response = self.client.post(
            f"/api/projects/{self.team.id}/hog_functions/",
            data={
                "name": "Site App Function",
                "hog": "export function onLoad() { console.log('Hello, site_app'); }",
                "type": "site_app",
            },
        )

        assert response.status_code == status.HTTP_201_CREATED, response.json()
        assert response.json()["bytecode"] is None
        assert "Hello, site_app" in response.json()["transpiled"]

    @patch("products.cdp.backend.site_functions.transpile", side_effect=mock_transpile)
    def test_create_hog_function_with_site_destination_type(self, mock_transpile_fn):
        response = self.client.post(
            f"/api/projects/{self.team.id}/hog_functions/",
            data={
                "name": "Site Destination Function",
                "hog": "export function onLoad() { console.log('Hello, site_destination'); }",
                "type": "site_destination",
            },
        )

        assert response.status_code == status.HTTP_201_CREATED, response.json()
        assert response.json()["bytecode"] is None
        assert "Hello, site_destination" in response.json()["transpiled"]

    def test_cannot_modify_type_of_existing_hog_function(self):
        response = self.client.post(
            f"/api/projects/{self.team.id}/hog_functions/",
            data=EXAMPLE_FULL,
        )

        assert response.status_code == status.HTTP_201_CREATED, response.json()

        response = self.client.patch(
            f"/api/projects/{self.team.id}/hog_functions/{response.json()['id']}/",
            data={"type": "site_app"},
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        assert response.json() == {
            "attr": "type",
            "detail": "Cannot modify the type of an existing function",
            "code": "invalid_input",
            "type": "validation_error",
        }

    def test_cannot_create_warehouse_source_webhook_via_api(self):
        response = self.client.post(
            f"/api/projects/{self.team.id}/hog_functions/",
            data={
                **EXAMPLE_FULL,
                "type": "warehouse_source_webhook",
            },
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        assert response.json() == {
            "attr": "type",
            "detail": "Cannot create or modify warehouse source webhook functions via this API.",
            "code": "invalid_input",
            "type": "validation_error",
        }

    def test_cannot_update_to_warehouse_source_webhook_via_api(self):
        response = self.client.post(
            f"/api/projects/{self.team.id}/hog_functions/",
            data=EXAMPLE_FULL,
        )
        assert response.status_code == status.HTTP_201_CREATED, response.json()

        response = self.client.patch(
            f"/api/projects/{self.team.id}/hog_functions/{response.json()['id']}/",
            data={"type": "warehouse_source_webhook"},
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        assert response.json() == {
            "attr": "type",
            "detail": "Cannot create or modify warehouse source webhook functions via this API.",
            "code": "invalid_input",
            "type": "validation_error",
        }

    def test_cannot_create_legacy_destination_via_api(self):
        response = self.client.post(
            f"/api/projects/{self.team.id}/hog_functions/",
            data={
                **EXAMPLE_FULL,
                "type": "legacy_destination",
            },
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        assert response.json() == {
            "attr": "type",
            "detail": "Cannot create legacy destination functions via this API.",
            "code": "invalid_input",
            "type": "validation_error",
        }

    def test_can_disable_a_migrated_legacy_destination(self):
        # The serializer resolves template_id on update, so the row has to exist
        HogFunctionTemplate.objects.create(
            template_id="plugin-customerio-plugin",
            sha="1",
            name="Customer.io",
            code="",
            inputs_schema=[{"key": "customerioSiteId", "type": "string"}],
            type="legacy_destination",
        )
        hog_function = HogFunction.objects.create(
            team=self.team,
            name="Migrated",
            type="legacy_destination",
            template_id="plugin-customerio-plugin",
            enabled=True,
            inputs_schema=[{"key": "customerioSiteId", "type": "string"}],
            inputs={"customerioSiteId": {"value": "site-1"}},
        )

        response = self.client.patch(
            f"/api/projects/{self.team.id}/hog_functions/{hog_function.id}/",
            data={"enabled": False},
        )

        assert response.status_code == status.HTTP_200_OK, response.json()
        hog_function.refresh_from_db()
        assert hog_function.enabled is False

    def test_transpiled_field_not_populated_for_other_types(self):
        response = self.client.post(
            f"/api/projects/{self.team.id}/hog_functions/",
            data=EXAMPLE_FULL,
        )

        assert response.status_code == status.HTTP_201_CREATED, response.json()
        assert response.json()["bytecode"] is not None
        assert response.json()["transpiled"] is None

    def test_create_hog_function_with_invalid_typescript(self):
        response = self.client.post(
            f"/api/projects/{self.team.id}/hog_functions/",
            data={
                "name": "Invalid Site App Function",
                "hog": "export function onLoad() { console.log('Missing closing brace');",
                "type": "site_app",
            },
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        assert "detail" in response.json()
        assert "Error in TypeScript code" in response.json()["detail"]

    @patch("products.cdp.backend.site_functions.transpile", side_effect=mock_transpile)
    def test_create_typescript_destination_with_inputs(self, mock_transpile_fn):
        payload = {
            "name": "TypeScript Destination Function",
            "hog": "export function onLoad() { console.log(inputs.message); }",
            "type": "site_destination",
            "inputs_schema": [
                {"key": "message", "type": "string", "label": "Message", "required": True},
            ],
            "inputs": {
                "message": {
                    "value": "Hello, TypeScript {arrayMap(a -> a, [1, 2, 3])}!",
                },
            },
        }

        response = self.client.post(
            f"/api/projects/{self.team.id}/hog_functions/",
            data=payload,
        )
        result = response.json()

        assert response.status_code == status.HTTP_201_CREATED, response.json()
        assert result["bytecode"] is None
        assert "Hello, TypeScript" in result["transpiled"]
        inputs = result["inputs"]
        inputs["message"]["transpiled"]["stl"].sort()
        assert result["inputs"] == {
            "message": {
                "order": 0,
                "transpiled": {
                    "code": 'concat("Hello, TypeScript ", arrayMap(__lambda((a) => a), [1, 2, 3]), "!")',
                    "lang": "ts",
                    "stl": sorted(["__lambda", "concat", "arrayMap"]),
                },
                "value": "Hello, TypeScript {arrayMap(a -> a, [1, 2, 3])}!",
            }
        }

    @parameterized.expand(
        [
            ("required", {"required": True}, "inputs__required_field", "This field is required."),
            ("duplicate", {"key": "message"}, "inputs_schema", "Each input key must be unique. Remove duplicate keys."),
            (
                "secret",
                {"secret": True},
                "inputs_schema",
                "Mappings do not support secret inputs. Set secrets in the destination inputs instead.",
            ),
            (
                "secret_string",
                {"secret": "true"},
                "inputs_schema",
                "Mappings do not support secret inputs. Set secrets in the destination inputs instead.",
            ),
        ]
    )
    def test_validates_mappings(self, _name: str, schema_options: dict, error_attr: str, error_detail: str) -> None:
        payload = {
            "name": "TypeScript Destination Function",
            "hog": "export function onLoad() { console.log(inputs.message); }",
            "type": "site_destination",
            "mappings": [
                {
                    "inputs": {"message": {"value": "Hello, TypeScript {arrayMap(a -> a, [1, 2, 3])}!"}},
                    "inputs_schema": [
                        {"key": "message", "type": "string", "label": "Message", "required": True},
                        {"key": "required_field", "type": "string", "label": "Required", **schema_options},
                    ],
                },
            ],
        }

        def create(payload):
            response = self.client.post(
                f"/api/projects/{self.team.id}/hog_functions/",
                data=payload,
            )
            return response

        response = create(payload)
        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        assert response.json() == {
            "type": "validation_error",
            "code": "invalid_input",
            "detail": error_detail,
            "attr": f"mappings__0__{error_attr}",
        }

    @parameterized.expand([("default", {}), ("false", {"secret": False}), ("string_false", {"secret": "false"})])
    def test_compiles_valid_mappings(self, _name: str, schema_options: dict) -> None:
        payload = {
            "name": "TypeScript Destination Function",
            "hog": "print(inputs.message)",
            "type": "destination",
            "mappings": [
                {
                    "inputs": {"message": {"value": "Hello, {arrayMap(a -> a, [1, 2, 3])}!"}},
                    "inputs_schema": [
                        {"key": "message", "type": "string", "label": "Message", "required": True, **schema_options},
                    ],
                    "filters": {
                        "events": [{"id": "$pageview", "name": "$pageview", "type": "events", "order": 0}],
                        "filter_test_accounts": True,
                    },
                },
            ],
        }

        def create(payload):
            response = self.client.post(
                f"/api/projects/{self.team.id}/hog_functions/",
                data=payload,
            )
            return response

        response = create(payload)
        assert response.status_code == status.HTTP_201_CREATED, response.json()
        assert response.json()["mappings"] == [
            {
                "inputs_schema": [
                    {
                        "type": "string",
                        "key": "message",
                        "label": "Message",
                        "required": True,
                        "secret": False,
                        "hidden": False,
                    }
                ],
                "inputs": {
                    "message": {
                        "value": "Hello, {arrayMap(a -> a, [1, 2, 3])}!",
                        "bytecode": [
                            "_H",
                            1,
                            32,
                            "Hello, ",
                            52,
                            "lambda",
                            1,
                            0,
                            3,
                            36,
                            0,
                            38,
                            53,
                            0,
                            33,
                            1,
                            33,
                            2,
                            33,
                            3,
                            43,
                            3,
                            2,
                            "arrayMap",
                            2,
                            32,
                            "!",
                            2,
                            "concat",
                            3,
                        ],
                        "bytecode_contract": RUNTIME_CONTRACT,
                        "order": 0,
                    }
                },
                "filters": {
                    "source": "events",
                    "events": [{"id": "$pageview", "name": "$pageview", "type": "events", "order": 0}],
                    "bytecode": [
                        "_H",
                        1,
                        32,
                        "%@posthog.com%",
                        32,
                        "email",
                        32,
                        "properties",
                        32,
                        "person",
                        1,
                        3,
                        2,
                        "toString",
                        1,
                        20,
                        32,
                        "$pageview",
                        32,
                        "event",
                        1,
                        1,
                        11,
                        3,
                        2,
                    ],
                    "bytecode_contract": RUNTIME_CONTRACT,
                    "filter_test_accounts": True,
                },
            }
        ]

    def test_transformation_type_gets_execution_order_automatically(self):
        # Create first transformation function
        response1 = self.client.post(
            f"/api/projects/{self.team.id}/hog_functions/",
            data={
                "type": "transformation",
                "name": "First Transformation",
                "template_id": template_slack.id,
                "inputs": {
                    "slack_workspace": {"value": 1},
                    "channel": {"value": "#general"},
                },
            },
        )
        assert response1.status_code == status.HTTP_201_CREATED
        assert response1.json()["execution_order"] == 1

        # Create second transformation function
        response2 = self.client.post(
            f"/api/projects/{self.team.id}/hog_functions/",
            data={
                "type": "transformation",
                "name": "Second Transformation",
                "template_id": template_slack.id,
                "inputs": {
                    "slack_workspace": {"value": 1},
                    "channel": {"value": "#general"},
                },
            },
        )
        assert response2.status_code == status.HTTP_201_CREATED
        assert response2.json()["execution_order"] == 2

        # Create a non-transformation function - should not get execution_order
        response3 = self.client.post(
            f"/api/projects/{self.team.id}/hog_functions/",
            data={
                **EXAMPLE_FULL,  # This is fine for destination type
                "type": "destination",
                "name": "Destination Function",
            },
        )
        assert response3.status_code == status.HTTP_201_CREATED
        assert response3.json()["execution_order"] is None

    def test_list_hog_functions_ordered_by_execution_order_and_updated_at(self):
        # Create functions with different execution orders and update times
        # First create all functions with the same timestamp
        with time_machine.travel("2024-01-01T00:00:00Z", tick=False):
            self.client.post(
                f"/api/projects/{self.team.id}/hog_functions/",
                data={
                    **EXAMPLE_FULL,
                    "name": "Function 1",
                    "execution_order": 1,
                },
            ).json()

            self.client.post(
                f"/api/projects/{self.team.id}/hog_functions/",
                data={
                    **EXAMPLE_FULL,
                    "name": "Function 2",
                    "execution_order": 1,  # Same execution_order as fn1
                },
            ).json()

            self.client.post(
                f"/api/projects/{self.team.id}/hog_functions/",
                data={
                    **EXAMPLE_FULL,
                    "name": "Function 3",
                    "execution_order": 2,
                },
            ).json()

            self.client.post(
                f"/api/projects/{self.team.id}/hog_functions/",
                data={
                    **EXAMPLE_FULL,
                    "name": "Function 4",
                    "execution_order": None,  # No execution order
                },
            ).json()

        response = self.client.get(f"/api/projects/{self.team.id}/hog_functions/")
        assert response.status_code == status.HTTP_200_OK

        results = response.json()["results"]

        # Verify order: execution_order ASC, created_at ASC, nulls last
        assert [f["name"] for f in results] == [
            "Function 1",  # execution_order=1, created first
            "Function 2",  # execution_order=1, created second
            "Function 3",  # execution_order=2
            "Function 4",  # execution_order=null
        ]

    def test_can_call_a_test_invocation(self):
        with patch(
            "products.cdp.backend.api.hog_function.create_hog_invocation_test"
        ) as mock_create_hog_invocation_test:
            res = MagicMock(status_code=200, json=lambda: {"status": "success"})
            mock_create_hog_invocation_test.return_value = res

            response = self.client.post(
                f"/api/projects/{self.team.id}/hog_functions/new/invocations/",
                data={
                    "configuration": {
                        **EXAMPLE_FULL,
                    },
                },
            )

            assert response.status_code == status.HTTP_200_OK, response.json()
            assert response.json() == {"status": "success"}

            assert mock_create_hog_invocation_test.call_count == 1
            assert mock_create_hog_invocation_test.call_args_list[0].kwargs["team_id"] == self.team.id
            assert mock_create_hog_invocation_test.call_args_list[0].kwargs["hog_function_id"] == "new"
            assert (
                mock_create_hog_invocation_test.call_args_list[0].kwargs["payload"]["configuration"]["type"]
                == "destination"
            )
            assert mock_create_hog_invocation_test.call_args_list[0].kwargs["payload"]["configuration"]["inputs"][
                "url"
            ] == {
                "bytecode": [
                    "_H",
                    1,
                    Operation.STRING,
                    "http://localhost:2080/0e02d917-563f-4050-9725-aad881b69937",
                ],
                "bytecode_contract": RUNTIME_CONTRACT,
                "order": 0,
                "value": "http://localhost:2080/0e02d917-563f-4050-9725-aad881b69937",
            }

    @parameterized.expand(
        [
            ("saved_function_real_requests", True, False, False, None),
            ("saved_function_runs_its_stored_config", True, False, True, None),
            ("new_function_real_requests", False, False, False, None),
            ("new_function_mocked_requests", False, True, False, None),
            ("native_destination_ignores_mocking", False, True, False, "native-example"),
            ("segment_destination_ignores_mocking", True, True, False, "segment-example"),
        ]
    )
    def test_test_invocation_with_real_requests_is_logged_without_input_values(
        self,
        _name: str,
        saved: bool,
        mock_async_functions: bool,
        omit_stored_fields: bool,
        template_id: Optional[str],
    ):
        integration = Integration.objects.create(team=self.team, kind="slack", config={}, created_by=self.user)
        mapping_integration = Integration.objects.create(team=self.team, kind="slack", config={}, created_by=self.user)
        configuration = {
            **EXAMPLE_FULL,
            "inputs_schema": [
                *EXAMPLE_FULL["inputs_schema"],
                {"key": "workspace", "type": "integration", "integration": "slack"},
            ],
            "inputs": {
                **EXAMPLE_FULL["inputs"],
                "workspace": {"value": integration.id},
                "payload": {"value": {"event": "{event}", "team": "{inputs.workspace.team}"}},
            },
            "mappings": [
                {
                    "name": "Pageviews",
                    "inputs_schema": [
                        {"key": "mapping_workspace", "type": "integration", "integration": "slack"},
                        {"key": "mapping_text", "type": "string"},
                    ],
                    "inputs": {
                        "mapping_workspace": {"value": mapping_integration.id},
                        "mapping_text": {"value": "{{ inputs.mapping_workspace.team }}", "templating": "liquid"},
                    },
                }
            ],
        }
        if template_id:
            HogFunctionTemplate.objects.create(
                template_id=template_id,
                sha="1.0.0",
                name="Example",
                description="Example destination",
                code="return event",
                code_language="hog",
                inputs_schema=[],
                type="destination",
                status="stable",
                category=["Other"],
                free=True,
            )
            configuration["template_id"] = template_id
        function_id = "new"
        if saved:
            created = self.client.post(f"/api/projects/{self.team.id}/hog_functions/", data=configuration)
            assert created.status_code == status.HTTP_201_CREATED, created.json()
            function_id = created.json()["id"]

        tested_configuration = (
            {
                key: value
                for key, value in configuration.items()
                if key not in ("hog", "inputs", "inputs_schema", "mappings")
            }
            if omit_stored_fields
            else configuration
        )
        with patch("products.cdp.backend.api.hog_function.create_hog_invocation_test") as mock_invocation:
            mock_invocation.return_value = MagicMock(
                status_code=500,
                json=lambda: {"errors": ["Worker failed"], "request_origins": ["https://example.com"]},
            )
            response = self.client.post(
                f"/api/projects/{self.team.id}/hog_functions/{function_id}/invocations/",
                data={"configuration": tested_configuration, "mock_async_functions": mock_async_functions},
            )
        assert mock_invocation.call_count == 1, response.json()

        rows = list(ActivityLog.objects.filter(team_id=self.team.id, scope="HogFunction", activity="tested"))
        if mock_async_functions and not template_id:
            assert rows == []
            return
        assert len(rows) == 1
        assert rows[0].user == self.user
        assert rows[0].item_id == (function_id if saved else None)
        detail = rows[0].detail
        assert detail is not None
        assert detail["context"] == {
            "mock_async_functions": mock_async_functions,
            "integration_ids": sorted([integration.id, mapping_integration.id]),
            "input_keys": ["headers", "method", "payload", "url", "workspace"],
            "mapping_input_keys": ["mapping_text", "mapping_workspace"],
            "input_references": {"payload": ["workspace"]},
            "mapping_input_references": {"mapping_text": ["mapping_workspace"]},
            "hog": EXAMPLE_FULL["hog"],
            "request_origins": ["https://example.com"],
        }
        assert "0e02d917-563f-4050-9725-aad881b69937" not in json.dumps(detail)

    def test_test_invocation_with_real_requests_does_not_run_when_its_activity_log_write_fails(self):
        # Under `settings.TEST`, `log_activity` raises on every failed write, strict or not. The override
        # stays in its module, because route modules read `settings.TEST` when the URL conf loads.
        production_settings = UserSettingsHolder(settings)
        production_settings.TEST = False
        with (
            patch("products.cdp.backend.api.hog_function.create_hog_invocation_test") as mock_invocation,
            patch.object(ActivityLog.objects, "create", side_effect=DatabaseError("insert rejected")),
            patch("posthog.models.activity_logging.activity_log.settings", production_settings),
        ):
            response = self.client.post(
                f"/api/projects/{self.team.id}/hog_functions/new/invocations/",
                data={"configuration": EXAMPLE_FULL, "mock_async_functions": False},
            )
        assert response.status_code == status.HTTP_500_INTERNAL_SERVER_ERROR
        mock_invocation.assert_not_called()

    def test_test_invocation_rejects_a_posthog_connection_input(self):
        connection = Integration.objects.create(team=self.team, kind="posthog", created_by=self.user)

        with patch(
            "products.cdp.backend.api.hog_function.create_hog_invocation_test"
        ) as mock_create_hog_invocation_test:
            response = self.client.post(
                f"/api/projects/{self.team.id}/hog_functions/new/invocations/",
                data={
                    "configuration": {
                        **EXAMPLE_FULL,
                        "inputs_schema": [
                            *EXAMPLE_FULL["inputs_schema"],
                            {"key": "connection", "type": "integration", "integration": "slack"},
                        ],
                        "inputs": {**EXAMPLE_FULL["inputs"], "connection": {"value": connection.id}},
                    },
                },
            )

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        assert "PostHog connection" in json.dumps(response.json())
        mock_create_hog_invocation_test.assert_not_called()

    def test_test_invocation_of_unsaved_function_cannot_borrow_a_hidden_templates_reserved_calls(self):
        self._create_email_template()

        with patch(
            "products.cdp.backend.api.hog_function.create_hog_invocation_test"
        ) as mock_create_hog_invocation_test:
            response = self.client.post(
                f"/api/projects/{self.team.id}/hog_functions/new/invocations/",
                data={
                    "configuration": {
                        "type": "destination",
                        "name": "Sneaky",
                        "template_id": "template-email-test",
                        "hog": "sendEmail({'to': {'email': 'someone@example.com'}, 'subject': 'hi'})",
                        "inputs": {},
                    },
                    "mock_async_functions": False,
                },
            )

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        assert "is internal and cannot be used" in json.dumps(response.json())
        mock_create_hog_invocation_test.assert_not_called()

    @parameterized.expand(
        [
            ("errors_list", {"errors": ["Missing event"]}, ["Missing event"]),
            ("error_string", {"error": "Missing event"}, ["Missing event"]),
            ("no_body", None, ["Bad Gateway"]),
        ]
    )
    def test_failed_test_invocation_relays_the_worker_error(self, _name, worker_body, expected):
        with patch(
            "products.cdp.backend.api.hog_function.create_hog_invocation_test"
        ) as mock_create_hog_invocation_test:
            mock_create_hog_invocation_test.return_value = MagicMock(
                status_code=400 if worker_body else 502,
                json=(lambda: worker_body) if worker_body else MagicMock(side_effect=ValueError),
                text="Bad Gateway" if not worker_body else "",
            )

            response = self.client.post(
                f"/api/projects/{self.team.id}/hog_functions/new/invocations/",
                data={"configuration": {**EXAMPLE_FULL}},
            )

            assert response.json() == {"status": "error", "errors": expected}

    @parameterized.expand(
        [
            ("saved_source_webhook", True, "source_webhook", "return {'status': 200}", "webhook URL"),
            ("unsaved_source_webhook", False, "source_webhook", "return {'status': 200}", "webhook URL"),
            (
                "saved_site_app",
                True,
                "site_app",
                "export function onLoad() {}",
                "Only server-side destinations and transformations",
            ),
        ]
    )
    @patch("products.cdp.backend.site_functions.transpile", side_effect=mock_transpile)
    def test_test_invocation_refuses_a_type_the_worker_cannot_test(
        self,
        _name: str,
        saved: bool,
        function_type: str,
        hog: str,
        expected_detail: str,
        _mock_transpile: MagicMock,
    ) -> None:
        configuration = {**EXAMPLE_FULL, "type": function_type, "hog": hog}
        function_id = "new"
        if saved:
            created = self.client.post(f"/api/projects/{self.team.id}/hog_functions/", data=configuration)
            assert created.status_code == status.HTTP_201_CREATED, created.json()
            function_id = created.json()["id"]

        with patch(
            "products.cdp.backend.api.hog_function.create_hog_invocation_test"
        ) as mock_create_hog_invocation_test:
            mock_create_hog_invocation_test.return_value = MagicMock(
                status_code=400, json=lambda: {"error": "Missing event"}
            )
            response = self.client.post(
                f"/api/projects/{self.team.id}/hog_functions/{function_id}/invocations/",
                data={
                    "globals": {"request": {"body": {"order_id": "1"}, "headers": {}}},
                    **({} if saved else {"configuration": configuration}),
                },
            )

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        assert response.json()["attr"] == "configuration"
        assert expected_detail in response.json()["detail"]

    def test_webhook_source_saves_inputs_reading_request_variables(self) -> None:
        response = self.client.post(
            f"/api/projects/{self.team.id}/hog_functions/",
            data={
                **EXAMPLE_FULL,
                "type": "source_webhook",
                "hog": "return {'status': 200}",
                "inputs_schema": [{"key": "order", "type": "string", "label": "Order", "required": True}],
                "inputs": {"order": {"value": "{variables.order_id}"}},
            },
        )
        assert response.status_code == status.HTTP_201_CREATED, response.json()

    # warehouse_source_webhook is intentionally omitted: it's excluded from the viewset queryset
    # entirely (see test_warehouse_source_webhook_excluded), so its rerun endpoint 404s before the
    # rerunnable-type guard is ever reached — it can't exercise the 400 this test asserts.
    @parameterized.expand(
        [
            ("source_webhook",),
            ("transformation",),
            ("site_app",),
            ("site_destination",),
        ]
    )
    def test_rerun_rejected_for_non_rerunnable_type(self, hog_function_type):
        fn = HogFunction.objects.create(team=self.team, type=hog_function_type, hog="return event")

        with patch("products.cdp.backend.api.hog_function.rerun_hog_invocations") as mock_rerun:
            response = self.client.post(
                f"/api/projects/{self.team.id}/hog_functions/{fn.id}/rerun/",
                data={
                    "filter": {
                        "window_start": "2026-07-01T00:00:00Z",
                        "window_end": "2026-07-02T00:00:00Z",
                    }
                },
            )

            assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
            assert hog_function_type in response.json()["detail"]
            # The whole point: a non-rerunnable type must never reach the enqueue path.
            mock_rerun.assert_not_called()

    def test_rerun_rejected_when_function_disabled(self):
        fn = HogFunction.objects.create(team=self.team, type="destination", hog="return event", enabled=False)

        with patch("products.cdp.backend.api.hog_function.rerun_hog_invocations") as mock_rerun:
            response = self.client.post(
                f"/api/projects/{self.team.id}/hog_functions/{fn.id}/rerun/",
                data={
                    "filter": {
                        "window_start": "2026-07-01T00:00:00Z",
                        "window_end": "2026-07-02T00:00:00Z",
                    }
                },
            )

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        assert "disabled" in response.json()["detail"]
        # The worker drops invocations of disabled functions, so the enqueue path must not be reached.
        mock_rerun.assert_not_called()

    def test_rerun_allowed_for_destination(self):
        fn = HogFunction.objects.create(team=self.team, type="destination", hog="return event", enabled=True)

        with patch("products.cdp.backend.api.hog_function.rerun_hog_invocations") as mock_rerun:
            mock_rerun.return_value = MagicMock(status_code=200, json=lambda: {"rerun_job_id": "job-1"})

            response = self.client.post(
                f"/api/projects/{self.team.id}/hog_functions/{fn.id}/rerun/",
                data={
                    "filter": {
                        "window_start": "2026-07-01T00:00:00Z",
                        "window_end": "2026-07-02T00:00:00Z",
                    }
                },
            )

            assert response.status_code == status.HTTP_200_OK, response.json()
            assert mock_rerun.call_count == 1

    @parameterized.expand(
        [
            (
                "exact match wins over partial matches",
                ["Ad Sales", "Email Sales", "Sales", "Sales Funnel", "Weekly Sales", "Unrelated"],
                "Sales",
                "Sales",
                ["Unrelated"],
            ),
            (
                "typo / transposition still matches via trigram",
                ["Slack notification", "Unrelated"],
                "slcak",
                "Slack notification",
                ["Unrelated"],
            ),
            (
                "prefix-as-you-type",
                ["Marketing webhook", "Engineering metrics"],
                "Marke",
                "Marketing webhook",
                ["Engineering metrics"],
            ),
            (
                "case-insensitive: lower",
                ["Revenue webhook", "Engineering metrics"],
                "revenue",
                "Revenue webhook",
                ["Engineering metrics"],
            ),
            (
                "case-insensitive: upper",
                ["Revenue webhook", "Engineering metrics"],
                "REVENUE",
                "Revenue webhook",
                ["Engineering metrics"],
            ),
        ]
    )
    def test_list_filter_by_search_relevance(self, _name, function_names, search, expected_first, excluded):
        for name in function_names:
            HogFunction.objects.create(team=self.team, name=name, type="destination", hog="return event")

        response = self.client.get(f"/api/projects/{self.team.id}/hog_functions/", {"search": search})
        assert response.status_code == status.HTTP_200_OK
        result_names = [r["name"] for r in response.json()["results"]]

        assert result_names, f"expected at least one match for {search!r}, got nothing"
        assert result_names[0] == expected_first, f"expected {expected_first!r} first, got {result_names}"
        for name in excluded:
            assert name not in result_names, f"expected {name!r} excluded, got {result_names}"

    def test_list_filter_by_search_matches_description_with_lower_rank_than_name(self):
        name_match = HogFunction.objects.create(team=self.team, name="revenue", type="destination", hog="return event")
        description_match = HogFunction.objects.create(
            team=self.team,
            name="Q4 review",
            description="Quarterly revenue webhook",
            type="destination",
            hog="return event",
        )
        HogFunction.objects.create(team=self.team, name="Unrelated", type="destination", hog="return event")

        response = self.client.get(f"/api/projects/{self.team.id}/hog_functions/?search=revenue")
        assert response.status_code == status.HTTP_200_OK
        result_ids = [r["id"] for r in response.json()["results"]]

        assert result_ids[:2] == [str(name_match.id), str(description_match.id)]
        assert all(r["name"] != "Unrelated" for r in response.json()["results"])

    @parameterized.expand(
        [
            ("whitespace-only", "   "),
            ("empty", ""),
        ]
    )
    def test_list_filter_by_search_blank_returns_all(self, _name, search):
        a = HogFunction.objects.create(team=self.team, name="Alpha", type="destination", hog="return event")
        b = HogFunction.objects.create(team=self.team, name="Beta", type="destination", hog="return event")

        response = self.client.get(f"/api/projects/{self.team.id}/hog_functions/", {"search": search})
        assert response.status_code == status.HTTP_200_OK
        result_ids = {r["id"] for r in response.json()["results"]}

        assert {str(a.id), str(b.id)}.issubset(result_ids)

    @parameterized.expand(
        [
            ("plain symbols", "&|!"),
            ("sql-injection-shaped", "'; DROP TABLE--"),
        ]
    )
    def test_list_filter_by_search_pathological_input_does_not_500(self, _name, search):
        HogFunction.objects.create(team=self.team, name="Webhook overview", type="destination", hog="return event")

        response = self.client.get(f"/api/projects/{self.team.id}/hog_functions/", {"search": search})
        assert response.status_code == status.HTTP_200_OK

    def test_list_filter_by_search_nul_bytes_do_not_500(self):
        HogFunction.objects.create(team=self.team, name="Alpha", type="destination", hog="return event")
        response = self.client.get(f"/api/projects/{self.team.id}/hog_functions/", {"search": "\x00\x00\x00"})
        assert response.status_code == status.HTTP_200_OK

    def test_list_filter_by_search_handles_null_name_with_description_match(self):
        named_match = HogFunction.objects.create(
            team=self.team, name="Marketing webhook", type="destination", hog="return event"
        )
        unnamed_match = HogFunction.objects.create(
            team=self.team,
            name=None,
            description="A marketing-focused destination",
            type="destination",
            hog="return event",
        )

        response = self.client.get(f"/api/projects/{self.team.id}/hog_functions/?search=marketing")
        assert response.status_code == status.HTTP_200_OK
        result_ids = [r["id"] for r in response.json()["results"]]

        assert str(named_match.id) in result_ids
        assert str(unnamed_match.id) in result_ids
        assert result_ids.index(str(named_match.id)) < result_ids.index(str(unnamed_match.id)), (
            f"named match should rank above unnamed description match, got {result_ids}"
        )

    @parameterized.expand(
        [
            ("at cap (200)", 200, status.HTTP_200_OK),
            ("just over cap (201)", 201, status.HTTP_400_BAD_REQUEST),
            ("very long (10k)", 10_000, status.HTTP_400_BAD_REQUEST),
        ]
    )
    def test_list_filter_by_search_enforces_length_cap(self, _name, length, expected_status):
        response = self.client.get(f"/api/projects/{self.team.id}/hog_functions/", {"search": "a" * length})
        assert response.status_code == expected_status

        if expected_status == status.HTTP_400_BAD_REQUEST:
            body = response.json()
            assert body["attr"] == "search", f"expected error scoped to 'search', got {body}"
            assert "200 characters" in body["detail"], f"expected error detail to mention the cap, got {body['detail']}"

    @parameterized.expand(
        [
            ("email in name", "alerts+ops@example.com", "alerts+ops@example.com"),
            ("uuid in name", "run 1b9d6bcd-bbfd-4b2d-9b5d-ab8dfbbd4bed", "1b9d6bcd-bbfd-4b2d-9b5d-ab8dfbbd4bed"),
            ("dotted identifier", "com.acme.billing webhook", "com.acme.billing"),
        ]
    )
    def test_list_filter_by_search_matches_literal_substring_below_trigram_threshold(
        self, _name, function_name, search
    ):
        matching = HogFunction.objects.create(
            team=self.team, name=function_name, type="destination", hog="return event"
        )
        HogFunction.objects.create(team=self.team, name="Totally unrelated", type="destination", hog="return event")

        response = self.client.get(f"/api/projects/{self.team.id}/hog_functions/", {"search": search})
        assert response.status_code == status.HTTP_200_OK
        results = response.json()["results"]

        match_type_by_id = {r["id"]: r["search_match_type"] for r in results}
        assert match_type_by_id.get(str(matching.id)) == "exact", (
            "a literal substring must match and be labelled exact even when it scores below the trigram thresholds"
        )
        assert all(r["name"] != "Totally unrelated" for r in results)

    def test_list_filter_by_search_hides_similar_matches_when_exact_matches_exist(self):
        for name in ("slack notification", "notification slack", "slcak metrics", "Engineering metrics"):
            HogFunction.objects.create(team=self.team, name=name, type="destination", hog="return event")

        response = self.client.get(f"/api/projects/{self.team.id}/hog_functions/?search=slack")
        assert response.status_code == status.HTTP_200_OK
        results = response.json()["results"]

        match_type_by_name = {r["name"]: r["search_match_type"] for r in results}
        assert match_type_by_name == {
            "slack notification": "exact",
            "notification slack": "exact",
        }, "similar matches must be hidden when exact matches exist"

    def test_list_filter_by_search_decides_match_tier_after_type_filter(self):
        HogFunction.objects.create(team=self.team, name="slack notification", type="destination", hog="return event")
        HogFunction.objects.create(team=self.team, name="slcak transform", type="transformation", hog="return event")

        response = self.client.get(f"/api/projects/{self.team.id}/hog_functions/?search=slack&type=transformation")
        assert response.status_code == status.HTTP_200_OK
        results = response.json()["results"]

        assert [(r["name"], r["search_match_type"]) for r in results] == [("slcak transform", "similar")], (
            "an exact match removed by the type filter must not suppress the similar matches that survive it"
        )

    def test_list_filter_by_search_match_type_absent_without_search(self):
        HogFunction.objects.create(team=self.team, name="Alpha", type="destination", hog="return event")

        response = self.client.get(f"/api/projects/{self.team.id}/hog_functions/")
        assert response.status_code == status.HTTP_200_OK
        results = response.json()["results"]

        assert results
        assert all("search_match_type" not in r for r in results)

    def test_list_filter_by_search_surfaces_match_type_on_full_serializer(self):
        matching = HogFunction.objects.create(
            team=self.team, name="alerts+ops@example.com", type="destination", hog="return event"
        )

        response = self.client.get(
            f"/api/projects/{self.team.id}/hog_functions/",
            {"search": "alerts+ops@example.com", "full": "true"},
        )
        assert response.status_code == status.HTTP_200_OK
        match_type_by_id = {r["id"]: r["search_match_type"] for r in response.json()["results"]}
        assert match_type_by_id.get(str(matching.id)) == "exact", (
            "the full (?full=true) serializer must also surface search_match_type — it redeclares Meta.fields"
        )

    def test_can_update_with_null_filters(self):
        # First create a function with filters
        response = self.client.post(
            f"/api/projects/{self.team.id}/hog_functions/",
            data={
                "name": "Test Function",
                "type": "destination",
                "hog": "print('hello world')",
                "filters": {
                    "events": [{"id": "$pageview", "name": "$pageview", "type": "events", "order": 0}],
                    "filter_test_accounts": True,
                },
            },
        )
        assert response.status_code == status.HTTP_201_CREATED, response.json()
        function_id = response.json()["id"]

        # Verify filters were saved
        function = HogFunction.objects.get(id=function_id)
        assert function.filters is not None
        assert function.filters.get("events") is not None
        assert function.filters.get("filter_test_accounts") is True
        assert function.filters.get("bytecode") is not None

        # Now update the function with null filters
        response = self.client.patch(
            f"/api/projects/{self.team.id}/hog_functions/{function_id}/",
            data={"filters": None},
        )
        assert response.status_code == status.HTTP_200_OK, response.json()

        # Verify filters were updated to an empty object with valid bytecode
        function.refresh_from_db()
        assert function.filters is not None
        assert function.filters.get("events", None) is None
        assert function.filters.get("filter_test_accounts", None) is None
        assert function.filters.get("bytecode") is not None

        # Also test with empty object
        response = self.client.patch(
            f"/api/projects/{self.team.id}/hog_functions/{function_id}/",
            data={"filters": {}},
        )
        assert response.status_code == status.HTTP_200_OK, response.json()

        # Verify filters remain an empty object with valid bytecode
        function.refresh_from_db()
        assert function.filters is not None
        assert function.filters.get("events", None) is None
        assert function.filters.get("filter_test_accounts", None) is None
        assert function.filters.get("bytecode") is not None

    def test_transformation_rejects_inputs_referencing_unavailable_globals(self):
        # Realtime transformations only have project, event, and inputs in scope
        # (HogTransformerService.createInvocationGlobals). Saving an input template
        # that references person/groups/source must fail validation rather than
        # crash ingestion at runtime.
        response = self.client.post(
            f"/api/projects/{self.team.id}/hog_functions/",
            data={
                "name": "Bad transformation",
                "type": "transformation",
                "hog": "return event",
                "enabled": False,
                "inputs_schema": [{"key": "pid", "type": "string", "required": False}],
                "inputs": {"pid": {"value": "person_id = {person?.id}"}},
            },
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        assert response.json() == {
            "type": "validation_error",
            "code": "invalid_input",
            "attr": "inputs__pid",
            "detail": (
                "Invalid template: Variable not available in transformations: person. "
                "Transformations only have access to project, event, and inputs."
            ),
        }

    def test_destination_rejects_inputs_referencing_unavailable_globals(self):
        response = self.client.post(
            f"/api/projects/{self.team.id}/hog_functions/",
            data={
                **EXAMPLE_FULL,
                "inputs": {**EXAMPLE_FULL["inputs"], "url": {"value": "https://example.com/{distinct_id}"}},
            },
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        assert response.json()["attr"] == "inputs__url"
        assert response.json()["detail"] == (
            "Invalid template: Variable not available in inputs: distinct_id. Inputs can read event, person, "
            "groups, project, source and inputs, and in a workflow also variables."
        )

        response = self.client.post(
            f"/api/projects/{self.team.id}/hog_functions/",
            data={
                **EXAMPLE_FULL,
                "inputs": {**EXAMPLE_FULL["inputs"], "url": {"value": "https://example.com/{event.distinct_id}"}},
            },
        )
        assert response.status_code == status.HTTP_201_CREATED, response.json()

    def test_destination_rejects_inputs_reading_workflow_variables(self) -> None:
        response = self.client.post(
            f"/api/projects/{self.team.id}/hog_functions/",
            data={
                **EXAMPLE_FULL,
                "inputs": {**EXAMPLE_FULL["inputs"], "url": {"value": "https://example.com/{variables.ticket_number}"}},
            },
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        assert response.json()["attr"] == "inputs__url"
        assert response.json()["detail"] == (
            "Invalid template: Variable not available in inputs: variables. Inputs can read event, person, "
            "groups, project, source and inputs, and in a workflow also variables."
        )

    @parameterized.expand(
        [
            # An input saved before this check must not trap the function: disabling or deleting it
            # stays possible, while any save that leaves it enabled is still rejected.
            ("disable_allowed", True, {"enabled": False}, status.HTTP_200_OK),
            ("delete_allowed", True, {"deleted": True}, status.HTTP_200_OK),
            ("edit_while_disabled_allowed", False, {"name": "renamed"}, status.HTTP_200_OK),
            ("enable_blocked", False, {"enabled": True}, status.HTTP_400_BAD_REQUEST),
            ("edit_while_enabled_blocked", True, {"name": "renamed"}, status.HTTP_400_BAD_REQUEST),
        ]
    )
    def test_unavailable_input_global_only_blocks_saves_that_leave_function_enabled(
        self, _name, initial_enabled, patch, expected
    ):
        function = HogFunction.objects.create(
            team=self.team,
            name="Saved before the check",
            type="destination",
            hog="fetch(inputs.url)",
            inputs_schema=[{"key": "url", "type": "string", "required": True}],
            inputs={"url": {"value": "https://example.com/{distinct_id}"}},
            enabled=initial_enabled,
        )
        response = self.client.patch(f"/api/projects/{self.team.id}/hog_functions/{function.id}/", data=patch)
        assert response.status_code == expected, response.json()
        if expected == status.HTTP_400_BAD_REQUEST:
            assert response.json()["attr"] == "inputs__url"

    def test_limits_transformation_functions_per_team(self):
        """Test that we can create unlimited disabled transformations but only 20 enabled ones"""
        # 1. Create several disabled transformations (more than the limit)
        for i in range(5):
            response = self.client.post(
                f"/api/projects/{self.team.id}/hog_functions/",
                data={
                    "name": f"Disabled Transformation {i}",
                    "type": "transformation",
                    "hog": "return event",
                    "enabled": False,
                },
            )
            assert response.status_code == status.HTTP_201_CREATED

        # 2. Create enabled transformations up to the limit
        for i in range(MAX_TRANSFORMATIONS_PER_TEAM):
            response = self.client.post(
                f"/api/projects/{self.team.id}/hog_functions/",
                data={
                    "name": f"Enabled Transformation {i}",
                    "type": "transformation",
                    "hog": "return event",
                    "enabled": True,
                },
            )
            assert response.status_code == status.HTTP_201_CREATED

        # 3. Verify we hit the limit when trying to create one more enabled transformation
        response = self.client.post(
            f"/api/projects/{self.team.id}/hog_functions/",
            data={
                "name": "One Too Many",
                "type": "transformation",
                "hog": "return event",
                "enabled": True,
            },
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "Maximum of 20 enabled transformation functions" in response.json()["detail"]

        # 4. Verify we can still create disabled transformations when at the limit
        response = self.client.post(
            f"/api/projects/{self.team.id}/hog_functions/",
            data={
                "name": "Another Disabled",
                "type": "transformation",
                "hog": "return event",
                "enabled": False,
            },
        )
        assert response.status_code == status.HTTP_201_CREATED

        # 5. Test that we can enable after deleting an enabled one
        # First delete an enabled transformation
        enabled_transformation = HogFunction.objects.filter(
            team=self.team, type="transformation", deleted=False, enabled=True
        ).first()

        assert enabled_transformation is not None, "No enabled transformation found to delete"
        self.client.patch(
            f"/api/projects/{self.team.id}/hog_functions/{enabled_transformation.id}/",
            data={"deleted": True},
        )

        # Then enable a disabled transformation
        disabled_transformation = HogFunction.objects.filter(
            team=self.team, type="transformation", deleted=False, enabled=False
        ).first()

        assert disabled_transformation is not None, "No disabled transformation found to enable"
        response = self.client.patch(
            f"/api/projects/{self.team.id}/hog_functions/{disabled_transformation.id}/",
            data={"enabled": True},
        )
        assert response.status_code == status.HTTP_200_OK

    def test_validates_raw_hog_code_size(self):
        """Test that we validate the raw HOG code size before compiling it."""
        # Generate a large HOG code string that exceeds the maximum allowed size
        large_hog_code = "return " + "x" * (MAX_HOG_CODE_SIZE_BYTES + 1000)

        # Try to create a function with HOG code exceeding the size limit
        # No need to mock compile_hog as we're checking the string size directly
        response = self.client.post(
            f"/api/projects/{self.team.id}/hog_functions/",
            data={
                "name": "Large HOG Code Function",
                "type": "transformation",
                "hog": large_hog_code,
            },
        )

        # Verify the creation was rejected with the correct error
        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        assert "HOG code exceeds maximum size" in response.json()["detail"]
        assert f"{MAX_HOG_CODE_SIZE_BYTES // 1024}KB" in response.json()["detail"]

    def test_validates_raw_hog_code_size_during_update(self):
        """Test that we validate the raw HOG code size when updating an existing function."""
        # First create a hog function with small, valid code
        response = self.client.post(
            f"/api/projects/{self.team.id}/hog_functions/",
            data={
                "name": "Valid HOG Code Function",
                "type": "transformation",
                "hog": "return event",
            },
        )

        assert response.status_code == status.HTTP_201_CREATED, response.json()
        function_id = response.json()["id"]

        # Generate a large HOG code string for the update that exceeds the limit
        large_hog_code = "return " + "x" * (MAX_HOG_CODE_SIZE_BYTES + 1000)

        # Update the function with large HOG code
        update_response = self.client.patch(
            f"/api/projects/{self.team.id}/hog_functions/{function_id}/",
            data={
                "hog": large_hog_code,
            },
        )

        # Verify the update was rejected with the correct error
        assert update_response.status_code == status.HTTP_400_BAD_REQUEST, update_response.json()
        assert "HOG code exceeds maximum size" in update_response.json()["detail"]
        assert f"{MAX_HOG_CODE_SIZE_BYTES // 1024}KB" in update_response.json()["detail"]

    def test_transformation_undeletion_puts_at_end(self, *args):
        """Test that undeleted transformation functions are placed at the end of the execution order sequence."""

        # Create initial transformations
        response1 = self.client.post(
            f"/api/projects/{self.team.id}/hog_functions/",
            data={
                "name": "Transform A",
                "type": "transformation",
                "template_id": template_slack.id,
                "inputs": {
                    "slack_workspace": {"value": 1},
                    "channel": {"value": "#general"},
                },
            },
        )
        assert response1.status_code == status.HTTP_201_CREATED

        response2 = self.client.post(
            f"/api/projects/{self.team.id}/hog_functions/",
            data={
                "name": "Transform B",
                "type": "transformation",
                "template_id": template_slack.id,
                "inputs": {
                    "slack_workspace": {"value": 1},
                    "channel": {"value": "#general"},
                },
            },
        )
        assert response2.status_code == status.HTTP_201_CREATED
        fn_b_id = response2.json()["id"]

        # Delete function B
        delete_response = self.client.patch(
            f"/api/projects/{self.team.id}/hog_functions/{fn_b_id}/",
            data={"deleted": True},
        )
        assert delete_response.status_code == status.HTTP_200_OK

        # Create a third function
        response3 = self.client.post(
            f"/api/projects/{self.team.id}/hog_functions/",
            data={
                "name": "Transform C",
                "type": "transformation",
                "template_id": template_slack.id,
                "inputs": {
                    "slack_workspace": {"value": 1},
                    "channel": {"value": "#general"},
                },
            },
        )
        assert response3.status_code == status.HTTP_201_CREATED
        # At this point we should have A with order 1 and C with order 2
        list_response = self.client.get(f"/api/projects/{self.team.id}/hog_functions/")
        results = list_response.json()["results"]
        transformations = [f for f in results if f["type"] == "transformation"]
        assert len(transformations) == 2

        # Verify current order
        fn_orders = {f["name"]: f["execution_order"] for f in transformations}
        assert fn_orders["Transform A"] == 1
        assert fn_orders["Transform C"] == 2

        # Now undelete function B
        undelete_response = self.client.patch(
            f"/api/projects/{self.team.id}/hog_functions/{fn_b_id}/",
            data={"deleted": False},
        )
        assert undelete_response.status_code == status.HTTP_200_OK

        # Check order - B should now be at the end (order 3)
        list_response = self.client.get(f"/api/projects/{self.team.id}/hog_functions/")
        results = list_response.json()["results"]
        transformations = [f for f in results if f["type"] == "transformation"]
        assert len(transformations) == 3

        fn_orders = {f["name"]: f["execution_order"] for f in transformations}
        assert fn_orders["Transform A"] == 1
        assert fn_orders["Transform C"] == 2
        assert fn_orders["Transform B"] == 3

    def test_transformation_reenabling_puts_at_end(self, *args):
        """Test that re-enabled transformation functions are placed at the end of the execution order sequence."""

        # Create initial transformations - all enabled
        response1 = self.client.post(
            f"/api/projects/{self.team.id}/hog_functions/",
            data={
                "name": "Transform A",
                "type": "transformation",
                "template_id": template_slack.id,
                "enabled": True,
                "inputs": {
                    "slack_workspace": {"value": 1},
                    "channel": {"value": "#general"},
                },
            },
        )
        assert response1.status_code == status.HTTP_201_CREATED

        response2 = self.client.post(
            f"/api/projects/{self.team.id}/hog_functions/",
            data={
                "name": "Transform B",
                "type": "transformation",
                "template_id": template_slack.id,
                "enabled": True,
                "inputs": {
                    "slack_workspace": {"value": 1},
                    "channel": {"value": "#general"},
                },
            },
        )
        assert response2.status_code == status.HTTP_201_CREATED
        fn_b_id = response2.json()["id"]

        # Disable function B
        disable_response = self.client.patch(
            f"/api/projects/{self.team.id}/hog_functions/{fn_b_id}/",
            data={"enabled": False},
        )
        assert disable_response.status_code == status.HTTP_200_OK

        # Create a third function
        response3 = self.client.post(
            f"/api/projects/{self.team.id}/hog_functions/",
            data={
                "name": "Transform C",
                "type": "transformation",
                "template_id": template_slack.id,
                "enabled": True,
                "inputs": {
                    "slack_workspace": {"value": 1},
                    "channel": {"value": "#general"},
                },
            },
        )
        assert response3.status_code == status.HTTP_201_CREATED

        # Check current order before re-enabling
        list_response = self.client.get(f"/api/projects/{self.team.id}/hog_functions/")
        results = list_response.json()["results"]
        transformations = sorted(
            [f for f in results if f["type"] == "transformation"], key=lambda x: x["execution_order"] or 999
        )

        # Verify current order (B is disabled but still in the list)
        fn_orders = {f["name"]: {"order": f["execution_order"], "enabled": f["enabled"]} for f in transformations}
        assert fn_orders["Transform A"]["order"] == 1
        assert fn_orders["Transform B"]["order"] == 2 and not fn_orders["Transform B"]["enabled"]
        assert fn_orders["Transform C"]["order"] == 3

        # Now re-enable function B without specifying an execution_order
        reenable_response = self.client.patch(
            f"/api/projects/{self.team.id}/hog_functions/{fn_b_id}/",
            data={"enabled": True},
        )
        assert reenable_response.status_code == status.HTTP_200_OK

        # Check order - B should now be at the end
        list_response = self.client.get(f"/api/projects/{self.team.id}/hog_functions/")
        results = list_response.json()["results"]
        transformations = sorted(
            [f for f in results if f["type"] == "transformation"], key=lambda x: x["execution_order"] or 999
        )

        fn_orders = {f["name"]: f["execution_order"] for f in transformations}
        assert str(fn_orders["Transform A"]) == "1", "A should still have order 1"
        assert str(fn_orders["Transform C"]) == "3", "C should remain at order 3"
        assert str(fn_orders["Transform B"]) == "4", "B should now be at the end (order 4)"

    def test_transformation_normal_execution_order_update(self, *args):
        """Test updating execution_order for a transformation function directly."""

        # Create three transformations with consecutive orders
        response1 = self.client.post(
            f"/api/projects/{self.team.id}/hog_functions/",
            data={
                "name": "Transform A",
                "type": "transformation",
                "template_id": template_slack.id,
                "inputs": {
                    "slack_workspace": {"value": 1},
                    "channel": {"value": "#general"},
                },
            },
        )
        assert response1.status_code == status.HTTP_201_CREATED

        response2 = self.client.post(
            f"/api/projects/{self.team.id}/hog_functions/",
            data={
                "name": "Transform B",
                "type": "transformation",
                "template_id": template_slack.id,
                "inputs": {
                    "slack_workspace": {"value": 1},
                    "channel": {"value": "#general"},
                },
            },
        )
        assert response2.status_code == status.HTTP_201_CREATED
        fn_b_id = response2.json()["id"]

        response3 = self.client.post(
            f"/api/projects/{self.team.id}/hog_functions/",
            data={
                "name": "Transform C",
                "type": "transformation",
                "template_id": template_slack.id,
                "inputs": {
                    "slack_workspace": {"value": 1},
                    "channel": {"value": "#general"},
                },
            },
        )
        assert response3.status_code == status.HTTP_201_CREATED

        # Verify initial order: A=1, B=2, C=3
        list_response = self.client.get(f"/api/projects/{self.team.id}/hog_functions/")
        results = list_response.json()["results"]
        transformations = [f for f in results if f["type"] == "transformation"]
        assert len(transformations) == 3

        fn_orders = {f["name"]: f["execution_order"] for f in transformations}
        assert str(fn_orders["Transform A"]) == "1"
        assert str(fn_orders["Transform B"]) == "2"
        assert str(fn_orders["Transform C"]) == "3"

        # Test 1: Update B's execution_order to match A (both will have order 1)
        update_response = self.client.patch(
            f"/api/projects/{self.team.id}/hog_functions/{fn_b_id}/",
            data={"execution_order": 1},
        )
        assert update_response.status_code == status.HTTP_200_OK

        # Check the updated orders
        list_response = self.client.get(f"/api/projects/{self.team.id}/hog_functions/")
        results = list_response.json()["results"]
        transformations = [f for f in results if f["type"] == "transformation"]

        # Order by function name for verification
        fn_orders = {f["name"]: f["execution_order"] for f in transformations}
        assert str(fn_orders["Transform A"]) == "1", "A should still have order 1"
        assert str(fn_orders["Transform B"]) == "1", "B should now have order 1"
        assert str(fn_orders["Transform C"]) == "3", "C should remain at order 3"

        # In results, B should be first because it was most recently updated
        names_in_order = [f["name"] for f in transformations]
        assert names_in_order[0] == "Transform B", "B should be first (order 1, most recently updated)"
        assert names_in_order[1] == "Transform A", "A should be second (order 1, updated earlier)"
        assert names_in_order[2] == "Transform C", "C should be last (order 3)"

    @parameterized.expand([("create",), ("reenable",), ("undelete",)])
    def test_transformation_placed_at_end_when_sibling_holds_max_execution_order(self, action: str):
        HogFunction.objects.create(
            team=self.team, name="Last", type="transformation", hog="return event", execution_order=MAX_EXECUTION_ORDER
        )

        if action == "create":
            response = self.client.post(
                f"/api/projects/{self.team.id}/hog_functions/",
                data={"name": "New", "type": "transformation", "hog": "return event"},
            )
            assert response.status_code == status.HTTP_201_CREATED, response.json()
        else:
            sibling = HogFunction.objects.create(
                team=self.team,
                name="Sibling",
                type="transformation",
                hog="return event",
                inputs_schema=[],
                execution_order=1,
                enabled=False,
                deleted=action == "undelete",
            )
            response = self.client.patch(
                f"/api/projects/{self.team.id}/hog_functions/{sibling.id}/",
                data={"enabled": True} if action == "reenable" else {"deleted": False},
            )
            assert response.status_code == status.HTTP_200_OK, response.json()

        assert response.json()["execution_order"] == MAX_EXECUTION_ORDER

    @parameterized.expand(
        [
            ("order_above_column_max", lambda id: {id: MAX_EXECUTION_ORDER + 1}, "less than or equal to"),
            ("key_not_a_uuid", lambda id: {id: 5, "not-a-uuid": 2}, "'not-a-uuid' is not a valid hog function UUID"),
            ("same_id_in_two_cases", lambda id: {id.upper(): 2, id: 3}, "'{id}' is listed more than once"),
        ]
    )
    def test_rearrange_rejects_invalid_orders_without_writing(self, _name, build_orders, expected_detail):
        function = HogFunction.objects.create(
            team=self.team, name="Transform", type="transformation", hog="return event", execution_order=1
        )

        response = self.client.patch(
            f"/api/projects/{self.team.id}/hog_functions/rearrange/",
            data={"orders": build_orders(str(function.id))},
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        assert expected_detail.format(id=function.id) in response.json()["detail"]
        function.refresh_from_db()
        assert function.execution_order == 1

    def test_rearrange_updates_function_named_by_uppercase_id(self):
        function = HogFunction.objects.create(
            team=self.team, name="Transform", type="transformation", hog="return event", execution_order=1
        )

        response = self.client.patch(
            f"/api/projects/{self.team.id}/hog_functions/rearrange/",
            data={"orders": {str(function.id).upper(): 5}},
        )

        assert response.status_code == status.HTTP_200_OK, response.json()
        function.refresh_from_db()
        assert function.execution_order == 5

    def test_create_in_folder(self):
        response = self.client.post(
            f"/api/projects/{self.team.id}/hog_functions/",
            data={
                "type": "destination",
                "name": "Fetch URL With Folder",
                "hog": "fetch(inputs.url);",
                "inputs": {
                    "url": {"value": "https://example.com"},
                },
                "_create_in_folder": "Special/Hog Destinations",
            },
        )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.json())
        hog_function_id = response.json()["id"]

        from posthog.models.file_system.file_system import FileSystem

        fs_entry = FileSystem.objects.filter(
            team=self.team,
            type="hog_function/destination",
            ref=str(hog_function_id),
        ).first()
        assert fs_entry is not None, "No FileSystem entry was created for this HogFunction."
        assert "Special/Hog Destinations" in fs_entry.path

    def test_hog_function_template_fk_set_on_create(self):
        """
        When creating a HogFunction with a template_id, the hog_function_template FK should be set to the latest template.
        When creating without a template_id, the FK should be null.
        """

        # Create a template in the DB
        _template = HogFunctionTemplate.objects.create(
            template_id="template-fk-test",
            sha="abcdef",
            name="FK Test Template",
            description="FK Test Template",
            code="return event",
            code_language="hog",
            inputs_schema=[],
            type="destination",
            status="alpha",
            category=[],
        )

        # Create a HogFunction with template_id
        response = self.client.post(
            f"/api/projects/{self.team.id}/hog_functions/",
            data={
                "name": "FK Test Function",
                "hog": "return event",
                "type": "destination",
                "template_id": "template-fk-test",
                "inputs": {},
            },
        )
        assert response.status_code == 201, response.json()
        hog_function_id = response.json()["id"]
        hog_function = HogFunction.objects.get(id=hog_function_id)
        assert hog_function.hog_function_template is not None, "FK should be set when template_id is provided"
        assert hog_function.hog_function_template.id == _template.id, "FK should point to the correct template"

        # Create a HogFunction without template_id
        response = self.client.post(
            f"/api/projects/{self.team.id}/hog_functions/",
            data={
                "name": "No Template FK",
                "hog": "return event",
                "type": "destination",
                "inputs": {},
            },
        )
        assert response.status_code == 201, response.json()
        hog_function_id = response.json()["id"]
        hog_function = HogFunction.objects.get(id=hog_function_id)
        assert hog_function.hog_function_template is None, "FK should be null when template_id is not provided"

    def test_hog_function_template_fk_validation_error_on_missing_template(self):
        """
        Creating a HogFunction with a template_id that does not exist in the DB should raise a validation error and not create the object.
        """
        from products.cdp.backend.models.hog_functions.hog_function import HogFunction

        initial_count = HogFunction.objects.count()
        with patch("products.cdp.backend.api.hog_function.capture_exception") as mock_capture_exception:
            response = self.client.post(
                f"/api/projects/{self.team.id}/hog_functions/",
                data={
                    "name": "Should Fail",
                    "hog": "return event",
                    "type": "destination",
                    "template_id": "nonexistent-template-id",
                    "inputs": {},
                },
            )
        assert response.status_code == 400, response.json()
        assert response.json()["attr"] == "template_id"
        assert "No template found for id 'nonexistent-template-id'" in response.json()["detail"]
        assert HogFunction.objects.count() == initial_count, "No HogFunction should be created on error"
        mock_capture_exception.assert_not_called()

    def test_list_with_custom_limit_parameter(self):
        """
        Test that the limit parameter allows fetching more than the default 100 items.
        This verifies the frontend fix that adds limit=300 to HogFunction list requests.
        """
        # Create 150 hog functions (more than the default page size of 100)
        for i in range(150):
            response = self.client.post(
                f"/api/projects/{self.team.id}/hog_functions/",
                data={
                    "name": f"Test Function {i:03d}",
                    "hog": "return event",
                    "type": "destination",
                    "enabled": False,
                },
            )
            assert response.status_code == status.HTTP_201_CREATED, f"Failed to create function {i}: {response.json()}"

        # Test 1: Without limit parameter (should return default 100 due to pagination)
        response = self.client.get(f"/api/projects/{self.team.id}/hog_functions/")
        assert response.status_code == status.HTTP_200_OK
        assert len(response.json()["results"]) == 100, "Without limit, should return default page size of 100"
        assert response.json()["count"] == 150, "Total count should be 150"

        # Test 2: With limit=50 (should return only 50)
        response = self.client.get(f"/api/projects/{self.team.id}/hog_functions/?limit=50")
        assert response.status_code == status.HTTP_200_OK
        assert len(response.json()["results"]) == 50, "With limit=50, should return 50 items"
        assert response.json()["count"] == 150, "Total count should still be 150"

        # Test 3: With limit=300 (should return all 150)
        response = self.client.get(f"/api/projects/{self.team.id}/hog_functions/?limit=300")
        assert response.status_code == status.HTTP_200_OK
        assert len(response.json()["results"]) == 150, "With limit=300, should return all 150 items"
        assert response.json()["count"] == 150, "Total count should be 150"

        # Test 4: Verify that pagination still works with offset
        response = self.client.get(f"/api/projects/{self.team.id}/hog_functions/?limit=50&offset=100")
        assert response.status_code == status.HTTP_200_OK
        assert len(response.json()["results"]) == 50, "With limit=50 and offset=100, should return last 50 items"
        assert response.json()["count"] == 150, "Total count should still be 150"

    def _create_functions_from_template(self, count: int, with_template_fk: bool) -> None:
        template = HogFunctionTemplate.get_template(template_slack.id) if with_template_fk else None
        for i in range(count):
            HogFunction.objects.create(
                team=self.team,
                name=f"Query count function {i}",
                hog="return event",
                type="destination",
                enabled=False,
                created_by=self.user,
                template_id=template_slack.id,
                hog_function_template=template,
            )

    def _list_query_count(self, expected_results: int) -> int:
        url = f"/api/projects/{self.team.id}/hog_functions/"
        self.client.get(url)
        with CaptureQueriesContext(connection) as ctx:
            response = self.client.get(url)
        assert response.status_code == status.HTTP_200_OK
        results = response.json()["results"]
        assert len(results) == expected_results
        assert {row["template"]["id"] for row in results} == {template_slack.id}
        return len(ctx.captured_queries)

    @parameterized.expand([("with_template_fk", True), ("template_id_only", False)])
    def test_list_query_count_does_not_grow_with_function_count(self, _name: str, with_template_fk: bool) -> None:
        self._create_functions_from_template(2, with_template_fk)
        few = self._list_query_count(2)
        self._create_functions_from_template(4, with_template_fk)
        many = self._list_query_count(6)

        assert few == many, f"listing 6 functions cost {many} queries vs {few} for 2, so something N+1s"

    @patch("products.cdp.backend.api.hog_function.posthoganalytics.feature_enabled", return_value=False)
    def test_enable_backfills_blocked_without_feature_flag(self, mock_feature_enabled):
        """Test that enable_backfills is blocked when the feature flag is disabled."""
        # Create a hog function
        response = self.client.post(
            f"/api/projects/{self.team.id}/hog_functions/",
            data={
                **EXAMPLE_FULL,
                "name": "Test Backfill Function",
            },
        )
        assert response.status_code == status.HTTP_201_CREATED
        function_id = response.json()["id"]

        # Try to enable backfills without the feature flag
        response = self.client.post(
            f"/api/projects/{self.team.id}/hog_functions/{function_id}/enable_backfills/",
        )

        # Should be denied
        assert response.status_code == status.HTTP_403_FORBIDDEN
        assert response.json()["detail"] == "Backfilling Workflows is not enabled for this team."

        # Verify feature flag was checked correctly
        mock_feature_enabled.assert_called_once()
        call_args = mock_feature_enabled.call_args
        assert call_args[0][0] == "backfill-workflows-destination"

    def test_enable_backfills_blocked_for_non_event_source(self):
        response = self.client.post(
            f"/api/projects/{self.team.id}/hog_functions/",
            data={
                **EXAMPLE_FULL,
                "name": "Person Updates Function",
                "filters": {
                    "source": "person-updates",
                },
            },
        )
        assert response.status_code == status.HTTP_201_CREATED
        function_id = response.json()["id"]

        response = self.client.post(
            f"/api/projects/{self.team.id}/hog_functions/{function_id}/enable_backfills/",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json()["error"] == "Backfills are only supported for event-sourced destinations."

    @patch("products.cdp.backend.api.hog_function.posthoganalytics.feature_enabled", return_value=True)
    def test_enable_backfills_rejects_filters_a_batch_export_cannot_apply(self, _mock_feature_enabled):
        response = self.client.post(f"/api/projects/{self.team.id}/hog_functions/", data=EXAMPLE_FULL)
        assert response.status_code == status.HTTP_201_CREATED
        function_id = response.json()["id"]

        response = self.client.post(
            f"/api/projects/{self.team.id}/hog_functions/{function_id}/enable_backfills/",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json() == {"error": "Each filter must have a 'type' of one of: 'event', 'hogql', 'person'"}
        assert HogFunction.objects.get(id=function_id).batch_export_id is None


_LOG_FILTER_GROUP = {
    "type": "AND",
    "values": [
        {
            "type": "AND",
            "values": [{"key": "service.name", "operator": "exact", "value": "api", "type": "log_resource_attribute"}],
        }
    ],
}


class TestLogTransformationAPI(ClickhouseTestMixin, APIBaseTest, QueryMatchingTest):
    def setUp(self):
        super().setUp()
        patcher = patch("posthoganalytics.feature_enabled", return_value=True)
        self.mock_feature_enabled = patcher.start()
        self.addCleanup(patcher.stop)

    def _create_log_transformation(self, **kwargs):
        data = {
            "name": "Log transformation",
            "type": "transformation_log",
            "hog": "return record",
            "enabled": False,
            **kwargs,
        }
        return self.client.post(f"/api/projects/{self.team.id}/hog_functions/", data=data)

    def test_create_log_transformation(self):
        response = self._create_log_transformation()
        assert response.status_code == status.HTTP_201_CREATED, response.json()
        assert response.json()["type"] == "transformation_log"
        assert response.json()["execution_order"] == 1
        assert self.mock_feature_enabled.call_args[0][0] == "logs-transformations"

    def test_creation_blocked_without_feature_flag(self):
        self.mock_feature_enabled.return_value = False

        response = self._create_log_transformation()
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "Log transformations are not enabled for this team" in response.json()["detail"]

        # The flag does not gate other types
        response = self.client.post(
            f"/api/projects/{self.team.id}/hog_functions/",
            data={
                "name": "Event transformation",
                "type": "transformation",
                "hog": "return event",
                "enabled": False,
            },
        )
        assert response.status_code == status.HTTP_201_CREATED, response.json()

    def test_updates_allowed_when_feature_flag_is_off(self):
        function_id = self._create_log_transformation().json()["id"]

        self.mock_feature_enabled.return_value = False
        response = self.client.patch(
            f"/api/projects/{self.team.id}/hog_functions/{function_id}/",
            data={"name": "Renamed while flag off"},
        )
        assert response.status_code == status.HTTP_200_OK, response.json()

    @parameterized.expand(
        [
            (
                "filter_group_stored",
                {"filter_group": _LOG_FILTER_GROUP},
                status.HTTP_201_CREATED,
                _LOG_FILTER_GROUP,
            ),
            (
                "empty_filter_group_clears_filters",
                {"filter_group": {"type": "AND", "values": [{"type": "AND", "values": []}]}},
                status.HTTP_201_CREATED,
                None,
            ),
            ("empty", {}, status.HTTP_201_CREATED, None),
            (
                "empty_or_group_rejected",
                {"filter_group": {"type": "AND", "values": [{"type": "OR", "values": []}]}},
                status.HTTP_400_BAD_REQUEST,
                None,
            ),
            (
                "unwrapped_empty_group_rejected",
                {"filter_group": {"type": "AND", "values": []}},
                status.HTTP_400_BAD_REQUEST,
                None,
            ),
            (
                "event_filters_rejected",
                {"events": [{"id": "$pageview", "type": "events", "order": 0}]},
                status.HTTP_400_BAD_REQUEST,
                None,
            ),
            ("string_filter_group_rejected", {"filter_group": "bad"}, status.HTTP_400_BAD_REQUEST, None),
            (
                "null_leaf_rejected",
                {"filter_group": {"type": "AND", "values": [None]}},
                status.HTTP_400_BAD_REQUEST,
                None,
            ),
            (
                "non_log_leaf_type_rejected",
                {
                    "filter_group": {
                        "type": "AND",
                        "values": [
                            {
                                "type": "AND",
                                "values": [{"key": "email", "operator": "exact", "value": "a", "type": "person"}],
                            }
                        ],
                    }
                },
                status.HTTP_400_BAD_REQUEST,
                None,
            ),
            (
                "unsupported_operator_rejected",
                {
                    "filter_group": {
                        "type": "AND",
                        "values": [
                            {
                                "type": "AND",
                                "values": [{"key": "level", "operator": "is_date_before", "value": "x", "type": "log"}],
                            }
                        ],
                    }
                },
                status.HTTP_400_BAD_REQUEST,
                None,
            ),
            (
                "missing_value_rejected",
                {
                    "filter_group": {
                        "type": "AND",
                        "values": [
                            {"type": "AND", "values": [{"key": "env", "operator": "exact", "type": "log_attribute"}]}
                        ],
                    }
                },
                status.HTTP_400_BAD_REQUEST,
                None,
            ),
            (
                "empty_list_value_rejected",
                {
                    "filter_group": {
                        "type": "AND",
                        "values": [
                            {
                                "type": "AND",
                                "values": [
                                    {"key": "env", "operator": "icontains", "value": [], "type": "log_attribute"}
                                ],
                            }
                        ],
                    }
                },
                status.HTTP_400_BAD_REQUEST,
                None,
            ),
            (
                "empty_string_substring_rejected",
                {
                    "filter_group": {
                        "type": "AND",
                        "values": [
                            {
                                "type": "AND",
                                "values": [
                                    {"key": "env", "operator": "icontains", "value": "", "type": "log_attribute"}
                                ],
                            }
                        ],
                    }
                },
                status.HTTP_400_BAD_REQUEST,
                None,
            ),
            (
                "multi_value_substring_rejected",
                {
                    "filter_group": {
                        "type": "AND",
                        "values": [
                            {
                                "type": "AND",
                                "values": [
                                    {
                                        "key": "env",
                                        "operator": "icontains",
                                        "value": ["a", "b"],
                                        "type": "log_attribute",
                                    }
                                ],
                            }
                        ],
                    }
                },
                status.HTTP_400_BAD_REQUEST,
                None,
            ),
            (
                "empty_key_rejected",
                {
                    "filter_group": {
                        "type": "AND",
                        "values": [
                            {
                                "type": "AND",
                                "values": [{"key": "", "operator": "exact", "value": "prod", "type": "log_attribute"}],
                            }
                        ],
                    }
                },
                status.HTTP_400_BAD_REQUEST,
                None,
            ),
            (
                "oversized_key_rejected",
                {
                    "filter_group": {
                        "type": "AND",
                        "values": [
                            {
                                "type": "AND",
                                "values": [
                                    {"key": "k" * 1025, "operator": "exact", "value": "prod", "type": "log_attribute"}
                                ],
                            }
                        ],
                    }
                },
                status.HTTP_400_BAD_REQUEST,
                None,
            ),
            (
                "empty_exact_value_rejected",
                {
                    "filter_group": {
                        "type": "AND",
                        "values": [
                            {
                                "type": "AND",
                                "values": [{"key": "env", "operator": "exact", "value": "", "type": "log_attribute"}],
                            }
                        ],
                    }
                },
                status.HTTP_400_BAD_REQUEST,
                None,
            ),
            (
                "empty_string_in_list_rejected",
                {
                    "filter_group": {
                        "type": "AND",
                        "values": [
                            {
                                "type": "AND",
                                "values": [
                                    {"key": "env", "operator": "in", "value": ["prod", ""], "type": "log_attribute"}
                                ],
                            }
                        ],
                    }
                },
                status.HTTP_400_BAD_REQUEST,
                None,
            ),
            (
                "multi_value_comparison_rejected",
                {
                    "filter_group": {
                        "type": "AND",
                        "values": [
                            {
                                "type": "AND",
                                "values": [
                                    {"key": "status", "operator": "gt", "value": [100, 200], "type": "log_attribute"}
                                ],
                            }
                        ],
                    }
                },
                status.HTTP_400_BAD_REQUEST,
                None,
            ),
            (
                "re2_incompatible_regex_rejected",
                {
                    "filter_group": {
                        "type": "AND",
                        "values": [
                            {
                                "type": "AND",
                                "values": [
                                    {"key": "message", "operator": "regex", "value": "(?<=token=)\\S+", "type": "log"}
                                ],
                            }
                        ],
                    }
                },
                status.HTTP_400_BAD_REQUEST,
                None,
            ),
            (
                "valid_regex_stored",
                {
                    "filter_group": {
                        "type": "AND",
                        "values": [
                            {
                                "type": "AND",
                                "values": [
                                    {"key": "message", "operator": "regex", "value": "token=\\S+", "type": "log"}
                                ],
                            }
                        ],
                    }
                },
                status.HTTP_201_CREATED,
                {
                    "type": "AND",
                    "values": [
                        {
                            "type": "AND",
                            "values": [{"key": "message", "operator": "regex", "value": "token=\\S+", "type": "log"}],
                        }
                    ],
                },
            ),
            (
                "nested_empty_group_rejected",
                {
                    "filter_group": {
                        "type": "AND",
                        "values": [
                            {"type": "OR", "values": []},
                            {
                                "type": "AND",
                                "values": [
                                    {"key": "env", "operator": "exact", "value": "prod", "type": "log_attribute"}
                                ],
                            },
                        ],
                    }
                },
                status.HTTP_400_BAD_REQUEST,
                None,
            ),
            (
                "malformed_filter_group_rejected",
                {"filter_group": {"type": "AND", "values": [{"key": "service.name", "value": "api"}]}},
                status.HTTP_400_BAD_REQUEST,
                None,
            ),
        ]
    )
    def test_log_transformation_filters(self, _name, filters, expected_status, expected_filter_group):
        response = self._create_log_transformation(filters=filters)
        assert response.status_code == expected_status, response.json()
        if expected_status == status.HTTP_201_CREATED:
            assert response.json()["filters"].get("filter_group") == expected_filter_group

    def test_filter_group_rejected_for_event_transformations(self):
        response = self.client.post(
            f"/api/projects/{self.team.id}/hog_functions/",
            data={
                "name": "Event transformation",
                "type": "transformation",
                "hog": "return event",
                "enabled": False,
                "filters": {"filter_group": _LOG_FILTER_GROUP},
            },
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()

    def test_execution_order_is_scoped_per_type(self):
        event_response = self.client.post(
            f"/api/projects/{self.team.id}/hog_functions/",
            data={
                "name": "Event transformation",
                "type": "transformation",
                "hog": "return event",
                "enabled": False,
            },
        )
        assert event_response.status_code == status.HTTP_201_CREATED, event_response.json()
        assert event_response.json()["execution_order"] == 1

        # The first log transformation starts its own ordering rather than continuing
        # the event transformations' sequence
        log_response = self._create_log_transformation()
        assert log_response.status_code == status.HTTP_201_CREATED, log_response.json()
        assert log_response.json()["execution_order"] == 1

        second_log_response = self._create_log_transformation(name="Second log transformation")
        assert second_log_response.status_code == status.HTTP_201_CREATED
        assert second_log_response.json()["execution_order"] == 2

    def test_limits_enabled_log_transformations_per_team(self):
        for i in range(MAX_LOG_TRANSFORMATIONS_PER_TEAM):
            response = self._create_log_transformation(name=f"Enabled log transformation {i}", enabled=True)
            assert response.status_code == status.HTTP_201_CREATED, response.json()

        response = self._create_log_transformation(name="One too many", enabled=True)
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert (
            f"Maximum of {MAX_LOG_TRANSFORMATIONS_PER_TEAM} enabled transformation log functions"
            in response.json()["detail"]
        )

        # Disabled ones can still be created at the limit
        response = self._create_log_transformation(name="Disabled is fine", enabled=False)
        assert response.status_code == status.HTTP_201_CREATED

    def test_restoring_deleted_enabled_log_transformation_counts_against_cap(self):
        # Archiving an enabled function keeps enabled=True on the row; restoring it
        # with {"deleted": false} must re-enter the cap check, or archive-and-replace
        # cycles run double the allowed transformations.
        first = self._create_log_transformation(name="Original", enabled=True)
        assert first.status_code == status.HTTP_201_CREATED
        first_id = first.json()["id"]

        delete_response = self.client.patch(
            f"/api/projects/{self.team.id}/hog_functions/{first_id}/", data={"deleted": True}
        )
        assert delete_response.status_code == status.HTTP_200_OK

        for i in range(MAX_LOG_TRANSFORMATIONS_PER_TEAM):
            response = self._create_log_transformation(name=f"Replacement {i}", enabled=True)
            assert response.status_code == status.HTTP_201_CREATED, response.json()

        restore_response = self.client.patch(
            f"/api/projects/{self.team.id}/hog_functions/{first_id}/", data={"deleted": False}
        )
        assert restore_response.status_code == status.HTTP_400_BAD_REQUEST
        assert (
            f"Maximum of {MAX_LOG_TRANSFORMATIONS_PER_TEAM} enabled transformation log functions"
            in restore_response.json()["detail"]
        )

        # Under the cap, restore works: free a slot, then the restore succeeds.
        disable_response = self.client.patch(
            f"/api/projects/{self.team.id}/hog_functions/{first_id}/", data={"deleted": False, "enabled": False}
        )
        assert disable_response.status_code == status.HTTP_200_OK

        # The cap is per type: enabled event transformations are not blocked by it
        response = self.client.post(
            f"/api/projects/{self.team.id}/hog_functions/",
            data={
                "name": "Event transformation",
                "type": "transformation",
                "hog": "return event",
                "enabled": True,
            },
        )
        assert response.status_code == status.HTTP_201_CREATED, response.json()

    @parameterized.expand(
        [
            ("fetch", "fetch('https://example.com')\nreturn record"),
            ("postHogCapture", "postHogCapture({})\nreturn record"),
            ("event_global", "return event"),
            ("person_global", "let e := person.properties.email\nreturn record"),
        ]
    )
    def test_rejects_async_functions_and_unavailable_globals_in_hog_code(self, _name, hog):
        response = self._create_log_transformation(hog=hog)
        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()

    def test_allows_locals_loops_and_lambdas_in_hog_code(self):
        response = self._create_log_transformation(
            hog=(
                "fun redact(value) { return replaceAll(value, 'x', 'y') }\n"
                "let rec := record\n"
                "for (let key, value in rec.attributes) {\n"
                "    rec.attributes[key] := redact(value)\n"
                "}\n"
                "let mapped := arrayMap(x -> x, [1, 2])\n"
                "return rec"
            )
        )
        assert response.status_code == status.HTTP_201_CREATED, response.json()

    def test_rejects_inputs_referencing_event_globals(self):
        response = self._create_log_transformation(
            inputs_schema=[{"key": "eid", "type": "string", "required": False}],
            inputs={"eid": {"value": "event = {event.uuid}"}},
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.json()
        assert "Variable not available in log transformations: event" in response.json()["detail"]

    def test_allows_inputs_referencing_record_globals(self):
        response = self._create_log_transformation(
            inputs_schema=[{"key": "svc", "type": "string", "required": False}],
            inputs={"svc": {"value": "service = {record.service_name}"}},
        )
        assert response.status_code == status.HTTP_201_CREATED, response.json()

    def test_rearrange_log_transformations(self):
        first = self._create_log_transformation(name="A", enabled=True).json()
        second = self._create_log_transformation(name="B", enabled=True).json()

        response = self.client.patch(
            f"/api/projects/{self.team.id}/hog_functions/rearrange/",
            data={"orders": {first["id"]: 2, second["id"]: 1}},
        )

        assert response.status_code == status.HTTP_200_OK, response.json()
        results = response.json()
        assert [f["id"] for f in results] == [second["id"], first["id"]]
        assert [f["execution_order"] for f in results] == [1, 2]

    def test_rearrange_rejects_mixed_types(self):
        log_function = self._create_log_transformation(name="A", enabled=True).json()
        event_response = self.client.post(
            f"/api/projects/{self.team.id}/hog_functions/",
            data={"name": "Event transformation", "type": "transformation", "hog": "return event"},
        )
        assert event_response.status_code == status.HTTP_201_CREATED, event_response.json()
        event_function = event_response.json()

        response = self.client.patch(
            f"/api/projects/{self.team.id}/hog_functions/rearrange/",
            data={"orders": {log_function["id"]: 1, event_function["id"]: 2}},
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "different types" in response.json()["detail"]
