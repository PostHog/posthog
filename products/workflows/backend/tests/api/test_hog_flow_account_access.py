from copy import deepcopy
from datetime import UTC, datetime

from posthog.test.base import APIBaseTest
from unittest.mock import MagicMock, patch

from parameterized import parameterized
from rest_framework.exceptions import PermissionDenied

from posthog.constants import AvailableFeature
from posthog.models import OrganizationMembership, User

from products.access_control.backend.models.access_control import AccessControl
from products.cdp.backend.api.test.test_hog_function_templates import MOCK_NODE_TEMPLATES
from products.cdp.backend.templates.hog_function_template import sync_template_to_db
from products.customer_analytics.backend.facade.testing import create_account
from products.workflows.backend.models import HogFlow
from products.workflows.backend.models.hog_flow_schedule import HogFlowSchedule
from products.workflows.backend.presentation.views.hog_flow import set_workflow_enabled


class TestWorkflowAccountAccess(APIBaseTest):
    def setUp(self) -> None:
        super().setUp()
        self.organization.available_product_features = [
            {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL}
        ]
        self.organization.save()
        self.editor = User.objects.create_and_join(self.organization, "editor@example.com", None)
        self.membership = OrganizationMembership.objects.get(organization=self.organization, user=self.editor)
        self.client.force_login(self.editor)
        template = deepcopy(MOCK_NODE_TEMPLATES[0])
        template["inputs_schema"] = [
            {"key": "external_id", "type": "string", "label": "Account", "secret": False, "required": True}
        ]
        for template_id in (
            "template-posthog-get-account",
            "template-posthog-create-account",
            "template-posthog-update-account",
            "template-posthog-tag-account",
            "template-posthog-update-account-relationships",
            "template-posthog-update-account-property",
        ):
            template["id"] = template_id
            sync_template_to_db(template)
        self.actions = [
            {
                "id": "trigger",
                "name": "Trigger",
                "type": "trigger",
                "config": {
                    "type": "event",
                    "filters": {"events": [{"id": "$pageview", "name": "$pageview", "type": "events", "order": 0}]},
                },
            },
            {
                "id": "account",
                "name": "Account",
                "type": "function",
                "config": {
                    "template_id": "template-posthog-get-account",
                    "inputs": {"external_id": {"value": "{event.properties.account_id}"}},
                },
            },
        ]
        self.flow = HogFlow.objects.create(
            team=self.team, created_by=self.user, name="Account workflow", actions=self.actions, edges=[]
        )

    def _set_account_access(self, level: str) -> None:
        AccessControl.objects.create(
            team=self.team, resource="customer_analytics", access_level=level, organization_member=self.membership
        )

    def test_account_step_requires_registered_permissions(self) -> None:
        self._set_account_access("editor")
        with patch("products.workflows.backend.services.account_audience._provider", None):
            response = self.client.patch(
                f"/api/projects/{self.team.id}/hog_flows/{self.flow.id}",
                {"actions": self.actions},
                format="json",
            )

        self.assertEqual(403, response.status_code, response.json())

    @parameterized.expand(
        [
            ("read_denied", "get-account", "none", 403),
            ("read_allowed", "get-account", "viewer", 200),
            ("create_denied", "create-account", "viewer", 403),
            ("create_allowed", "create-account", "editor", 200),
            ("update_denied", "update-account", "viewer", 403),
            ("update_allowed", "update-account", "editor", 200),
            ("tags_denied", "tag-account", "viewer", 403),
            ("relationships_denied", "update-account-relationships", "viewer", 403),
            ("properties_denied", "update-account-property", "viewer", 403),
        ]
    )
    def test_saved_workflow_checks_editors_account_permission(
        self, _name: str, template_name: str, level: str, expected: int
    ) -> None:
        self._set_account_access(level)
        self.flow.actions[1]["config"]["template_id"] = f"template-posthog-{template_name}"
        self.flow.save(update_fields=["actions"])

        response = self.client.patch(
            f"/api/projects/{self.team.id}/hog_flows/{self.flow.id}",
            {"variables": [{"key": "account_id", "type": "string", "label": "Account", "default": "example"}]},
            format="json",
        )

        self.assertEqual(expected, response.status_code, response.json())
        self.flow.refresh_from_db()
        self.assertEqual(expected == 200, bool(self.flow.variables))

    def test_saved_workflow_respects_editors_account_restrictions(self) -> None:
        self._set_account_access("editor")
        account = create_account(team_id=self.team.id, external_id="restricted")
        AccessControl.objects.create(
            team=self.team,
            resource="account",
            resource_id=str(account.pk),
            access_level="none",
            organization_member=self.membership,
        )

        response = self.client.patch(
            f"/api/projects/{self.team.id}/hog_flows/{self.flow.id}", {"actions": self.actions}, format="json"
        )

        self.assertEqual(403, response.status_code, response.json())

    @parameterized.expand([("denied", "none", False), ("allowed", "editor", True)])
    def test_resume_checks_editors_account_permission(self, _name: str, level: str, allowed: bool) -> None:
        self._set_account_access(level)
        if allowed:
            self.assertEqual(
                "active",
                set_workflow_enabled(
                    team_id=self.team.id, user_id=self.editor.pk, workflow_id=self.flow.pk, enabled=True
                ),
            )
        else:
            with self.assertRaises(PermissionDenied):
                set_workflow_enabled(
                    team_id=self.team.id, user_id=self.editor.pk, workflow_id=self.flow.pk, enabled=True
                )
        self.flow.refresh_from_db()
        self.assertEqual("active" if allowed else "draft", self.flow.status)

    @parameterized.expand([("denied", "none", 403), ("allowed", "editor", 200)])
    def test_schedule_edit_checks_callers_account_permission(self, _name: str, level: str, expected: int) -> None:
        self._set_account_access(level)
        self.flow.status = "active"
        self.flow.save(update_fields=["status"])
        schedule = HogFlowSchedule.objects.create(
            team=self.team,
            hog_flow=self.flow,
            rrule="FREQ=DAILY;COUNT=1",
            starts_at=datetime(2026, 1, 1, tzinfo=UTC),
            timezone="UTC",
            status="completed",
        )
        response = self.client.patch(
            f"/api/projects/{self.team.id}/hog_flows/{self.flow.pk}/schedules/{schedule.pk}",
            {"rrule": "FREQ=DAILY"},
            format="json",
        )
        self.assertEqual(expected, response.status_code, response.json())
        schedule.refresh_from_db()
        self.assertEqual("active" if expected == 200 else "completed", schedule.status)

    @parameterized.expand([("denied", "none", 403), ("allowed", "viewer", 200)])
    def test_live_test_checks_callers_account_permission(self, _name: str, level: str, expected: int) -> None:
        self._set_account_access(level)
        with patch("products.workflows.backend.presentation.views.hog_flow.create_hog_flow_invocation_test") as invoke:
            invoke.return_value = MagicMock(status_code=200, json=lambda: {"status": "success"})
            response = self.client.post(
                f"/api/projects/{self.team.id}/hog_flows/{self.flow.id}/invocations/",
                {
                    "globals": {"event": {"event": "example", "distinct_id": "example"}},
                    "mock_async_functions": False,
                    "current_action_id": "account",
                    "account_action_user_id": self.user.pk,
                },
                format="json",
            )

        self.assertEqual(expected, response.status_code, response.json())
        if expected == 200:
            self.assertEqual(self.editor.pk, invoke.call_args.kwargs["payload"]["account_action_user_id"])
        else:
            invoke.assert_not_called()
