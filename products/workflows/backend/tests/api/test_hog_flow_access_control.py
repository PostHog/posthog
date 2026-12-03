import json
from typing import Any

import pytest
from posthog.test.base import APIBaseTest, ClickhouseTestMixin
from unittest.mock import MagicMock, patch

from django.conf import settings
from django.test import SimpleTestCase

import responses
from parameterized import parameterized
from rest_framework import status

from posthog.constants import AvailableFeature
from posthog.models.activity_logging.activity_log import ActivityLog
from posthog.models.organization import OrganizationMembership
from posthog.models.user import User

from products.access_control.backend.facade.testing import PropertyAccess, set_member_property_access
from products.access_control.backend.facade.user_access_control import ACCESS_CONTROL_RESOURCES, model_to_resource
from products.access_control.backend.models.access_control import AccessControl
from products.actions.backend.facade.testing import create_action
from products.workflows.backend.facade.contracts import WorkflowAccessDenied
from products.workflows.backend.models.hog_flow.hog_flow import HogFlow
from products.workflows.backend.models.hog_flow_batch_job import HogFlowBatchJob
from products.workflows.backend.models.hog_flow_schedule import HogFlowSchedule
from products.workflows.backend.presentation.views.hog_flow import set_workflow_enabled

TRIGGER_ACTION = {
    "id": "trigger_node",
    "name": "trigger_1",
    "type": "trigger",
    "config": {
        "type": "event",
        "filters": {"events": [{"id": "$pageview", "name": "$pageview", "type": "events", "order": 0}]},
    },
}

EXIT_ACTION = {"id": "exit_node", "name": "exit_1", "type": "exit", "config": {}}

# Any UUID — the parent workflow's object-level check rejects before the schedule is ever looked up.
MISSING_SCHEDULE_ID = "00000000-0000-0000-0000-000000000000"

CANCEL_PROXY = "products.workflows.backend.presentation.views.hog_flow.cancel_hog_flow_invocations"


class TestHogFlowResourceRegistration(SimpleTestCase):
    def test_hog_flow_is_a_controllable_resource(self):
        self.assertIn("hog_flow", ACCESS_CONTROL_RESOURCES)

    def test_hog_flow_model_maps_to_hog_flow_resource(self):
        self.assertEqual(model_to_resource(HogFlow()), "hog_flow")

    @parameterized.expand([("batch_job", HogFlowBatchJob), ("schedule", HogFlowSchedule)])
    def test_child_models_inherit_parent_hog_flow_resource(self, _name, model_cls):
        # Batch jobs and schedules have no route of their own, so access control on them resolves to the
        # parent workflow resource via the model_to_resource override.
        self.assertEqual(model_to_resource(model_cls()), "hog_flow")


@pytest.mark.ee
class TestHogFlowAccessControl(ClickhouseTestMixin, APIBaseTest):
    def setUp(self):
        super().setUp()

        self.organization.available_product_features = [
            {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL},
            {"key": AvailableFeature.ROLE_BASED_ACCESS, "name": AvailableFeature.ROLE_BASED_ACCESS},
        ]
        self.organization.save()

        self.viewer_user = User.objects.create_and_join(self.organization, "viewer@posthog.com", "testtest")
        self.editor_user = User.objects.create_and_join(self.organization, "editor@posthog.com", "testtest")
        self.no_access_user = User.objects.create_and_join(self.organization, "noaccess@posthog.com", "testtest")

        self.hog_flow = self._create_workflow(name="my_workflow")

    def _create_workflow(self, name="my_workflow", state=HogFlow.State.DRAFT) -> HogFlow:
        return HogFlow.objects.create(
            team=self.team,
            name=name,
            created_by=self.user,
            status=state,
            actions=[TRIGGER_ACTION],
            edges=[],
        )

    def _create_access_control(self, user, resource="hog_flow", resource_id=None, access_level="viewer"):
        membership = OrganizationMembership.objects.get(user=user, organization=self.organization)
        return AccessControl.objects.create(
            team=self.team,
            resource=resource,
            resource_id=resource_id,
            access_level=access_level,
            organization_member=membership,
        )

    def _create_project_default(self, resource="hog_flow", access_level="none"):
        return AccessControl.objects.create(
            team=self.team,
            resource=resource,
            resource_id=None,
            access_level=access_level,
            organization_member=None,
            role=None,
        )

    def _list_url(self) -> str:
        return f"/api/projects/{self.team.pk}/hog_flows"

    def _detail_url(self, flow_id=None) -> str:
        return f"/api/projects/{self.team.pk}/hog_flows/{flow_id or self.hog_flow.id}"

    def _create_payload(self, name="new_workflow") -> dict:
        return {"name": name, "actions": [TRIGGER_ACTION]}

    @parameterized.expand(
        [
            ("create", "post", "", "restricted", 403),
            ("update", "patch", "detail", "restricted", 403),
            ("test", "post", "invocations", "restricted", 403),
            ("rerun", "post", "rerun", "restricted", 403),
            ("logs", "get", "logs", "restricted", 403),
            ("results", "get", "invocation_results", "restricted", 403),
            ("count", "get", "invocation_results_count", "restricted", 403),
            ("result", "get", "invocation_results/example", "restricted", 403),
            ("assets", "get", "assets", "restricted", 403),
            ("read", "get", "detail", "restricted", 200),
            ("admin", "post", "", "admin", 201),
            ("member_override", "post", "", "granted", 201),
        ]
    )
    def test_property_permissions_apply_to_workflows(
        self, _name: str, method: str, action: str, access: PropertyAccess, expected_status: int
    ) -> None:
        user = self.user if access == "admin" else self.editor_user
        set_member_property_access(
            team=self.team,
            membership=OrganizationMembership.objects.get(organization=self.organization, user=user),
            access=access,
        )
        self._create_access_control(user, access_level="editor")
        self.client.force_login(user)
        url = self._list_url() if not action else self._detail_url()
        if action not in {"", "detail"}:
            url += f"/{action}"
        response = getattr(self.client, method)(url, data=self._create_payload(), format="json")

        assert response.status_code == expected_status, response.json()
        if expected_status == 403:
            assert "property access" in response.json()["detail"].lower()

    @parameterized.expand(
        [
            (f"{path}_{access}".replace("/", "_"), path, payload, access)
            for path, payload in (
                ("workflow_imports", {"source": "customerio", "campaigns": []}),
                ("workflow_data_suggestions/build", {}),
                ("hog_flow_templates", {}),
            )
            for access in ("restricted", "granted")
        ]
    )
    def test_property_permissions_apply_to_other_routes_that_write_workflows(
        self, _name: str, path: str, payload: dict, access: PropertyAccess
    ) -> None:
        set_member_property_access(
            team=self.team,
            membership=OrganizationMembership.objects.get(organization=self.organization, user=self.editor_user),
            access=access,
        )
        self._create_access_control(self.editor_user, access_level="editor")
        self.client.force_login(self.editor_user)

        response = self.client.post(f"/api/projects/{self.team.pk}/{path}/", data=payload, format="json")

        # The empty payload fails validation, so a granted member's 400 shows the request got past the check.
        assert response.status_code == (403 if access == "restricted" else 400), response.json()
        if access == "restricted":
            assert "property access" in response.json()["detail"].lower()

    @parameterized.expand(
        [
            ("viewer", "get", status.HTTP_200_OK),
            ("viewer", "patch", status.HTTP_403_FORBIDDEN),
            ("viewer", "delete", status.HTTP_403_FORBIDDEN),
            ("editor", "get", status.HTTP_200_OK),
            ("editor", "patch", status.HTTP_200_OK),
            ("editor", "delete", status.HTTP_204_NO_CONTENT),
            ("none", "get", status.HTTP_403_FORBIDDEN),
        ]
    )
    def test_access_level_matrix(self, access_level, method, expected_status):
        user = {"viewer": self.viewer_user, "editor": self.editor_user, "none": self.no_access_user}[access_level]
        self._create_access_control(user, access_level=access_level)
        self.client.force_login(user)

        if method == "get":
            response = self.client.get(self._detail_url())
        elif method == "patch":
            response = self.client.patch(self._detail_url(), data={"description": "updated"}, format="json")
        else:
            response = self.client.delete(self._detail_url())

        self.assertEqual(response.status_code, expected_status, getattr(response, "data", None))

    def test_user_access_level_in_retrieve_and_list(self):
        self._create_access_control(self.editor_user, access_level="editor")
        self.client.force_login(self.editor_user)

        retrieve = self.client.get(self._detail_url())
        self.assertEqual(retrieve.status_code, status.HTTP_200_OK)
        self.assertEqual(retrieve.json()["user_access_level"], "editor")

        list_response = self.client.get(self._list_url())
        self.assertEqual(list_response.status_code, status.HTTP_200_OK)
        results = list_response.json()["results"]
        self.assertTrue(results)
        self.assertTrue(all(row["user_access_level"] == "editor" for row in results))

    def test_project_default_none_blocks_retrieve(self):
        self._create_project_default(access_level="none")
        self.client.force_login(self.viewer_user)
        self.assertEqual(self.client.get(self._detail_url()).status_code, status.HTTP_403_FORBIDDEN)

    def test_object_level_none_blocks_and_excludes_from_list(self):
        self._create_access_control(self.viewer_user, access_level="viewer")
        self._create_access_control(self.viewer_user, resource_id=str(self.hog_flow.id), access_level="none")
        self.client.force_login(self.viewer_user)

        self.assertEqual(self.client.get(self._detail_url()).status_code, status.HTTP_403_FORBIDDEN)
        ids = [row["id"] for row in self.client.get(self._list_url()).json()["results"]]
        self.assertNotIn(str(self.hog_flow.id), ids)

    def test_create_blocked_without_resource_editor_access(self):
        # A project default of "none" leaves the member below editor, so create is rejected.
        self._create_project_default(access_level="none")
        self._create_access_control(self.viewer_user, access_level="viewer")
        self.client.force_login(self.viewer_user)
        response = self.client.post(self._list_url(), data=self._create_payload(), format="json")
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertFalse(HogFlow.objects.filter(team=self.team, name="new_workflow").exists())

    def test_create_allowed_with_resource_editor_access(self):
        self._create_access_control(self.editor_user, access_level="editor")
        self.client.force_login(self.editor_user)
        response = self.client.post(self._list_url(), data=self._create_payload(name="editor_create"), format="json")
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.json())
        self.assertTrue(HogFlow.objects.filter(team=self.team, name="editor_create").exists())

    @parameterized.expand([("trigger",), ("conversion",)])
    def test_action_reference_needs_viewer_access_unless_already_used(self, placement: str):
        action = create_action(
            team=self.team, name="restricted", steps_json=[{"event": "$pageview"}], created_by=self.user
        )
        self._create_access_control(self.editor_user, access_level="editor")
        self._create_access_control(
            self.editor_user, resource="action", resource_id=str(action.id), access_level="none"
        )
        filters = {"actions": [{"id": str(action.id), "name": "restricted", "type": "actions", "order": 0}]}
        definition: dict = (
            {"actions": [{**TRIGGER_ACTION, "config": {"type": "event", "filters": filters}}]}
            if placement == "trigger"
            else {"actions": [TRIGGER_ACTION], "conversion": {"events": [{"filters": filters}], "window": "7d"}}
        )
        stored = HogFlow.objects.create(
            team=self.team, name="uses_action", created_by=self.user, status=HogFlow.State.DRAFT, **definition
        )
        self.client.force_login(self.editor_user)

        created = self.client.post(self._list_url(), data={"name": "editor_action", **definition}, format="json")
        edited = self.client.patch(self._detail_url(stored.id), data=definition, format="json")
        with patch("products.workflows.backend.presentation.views.hog_flow.create_hog_flow_invocation_test") as invoke:
            invoke.return_value = MagicMock(status_code=200, json=lambda: {"status": "success"})
            tested = self.client.post(
                f"{self._detail_url(stored.id)}/invocations/",
                data={"configuration": definition, "globals": {"event": {"event": "$pageview"}}},
                format="json",
            )

        self.assertEqual(created.status_code, status.HTTP_400_BAD_REQUEST, created.json())
        self.assertFalse(HogFlow.objects.filter(team=self.team, name="editor_action").exists())
        self.assertEqual(edited.status_code, status.HTTP_200_OK, edited.json())
        self.assertEqual(tested.status_code, status.HTTP_200_OK, tested.json())

    @parameterized.expand(
        [
            ("batch_jobs_list", "get", "/batch_jobs", None),
            ("batch_jobs_create", "post", "/batch_jobs", {}),
            ("schedules_list", "get", "/schedules", None),
            ("schedules_create", "post", "/schedules", {"rrule": "FREQ=DAILY", "starts_at": "2026-01-01T00:00:00Z"}),
            ("schedule_update", "patch", f"/schedules/{MISSING_SCHEDULE_ID}", {"status": "paused"}),
            ("schedule_delete", "delete", f"/schedules/{MISSING_SCHEDULE_ID}", None),
            ("invocation_results", "get", "/invocation_results", None),
            ("invocations", "post", "/invocations", {"globals": {}}),
            (
                "graph",
                "patch",
                "/graph",
                {"operations": [{"op": "update_action", "id": "trigger_node", "patch": {"name": "x"}}]},
            ),
        ]
    )
    def test_custom_actions_enforce_object_level_access(self, _label, method, suffix, body):
        # An object-level "none" on the workflow must 403 every custom action — they all resolve the parent
        # workflow via self.get_object() first (and must not swallow the resulting PermissionDenied).
        self._create_access_control(self.no_access_user, resource_id=str(self.hog_flow.id), access_level="none")
        self.client.force_login(self.no_access_user)

        url = self._detail_url() + suffix
        client_method = getattr(self.client, method)
        response = client_method(url) if body is None else client_method(url, data=body, format="json")

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN, getattr(response, "data", response.content))

    def test_viewer_cannot_enable_workflow(self) -> None:
        self._create_access_control(self.viewer_user, resource_id=str(self.hog_flow.id), access_level="viewer")

        with self.assertRaises(WorkflowAccessDenied):
            set_workflow_enabled(
                team_id=self.team.pk, user_id=self.viewer_user.pk, workflow_id=self.hog_flow.id, enabled=True
            )

        self.hog_flow.refresh_from_db()
        assert self.hog_flow.status == HogFlow.State.DRAFT

    def test_global_metrics_omit_workflows_the_member_cannot_view(self) -> None:
        hidden = self._create_workflow(name="hidden_workflow")
        self._create_access_control(self.viewer_user, resource_id=str(hidden.id), access_level="none")
        self.client.force_login(self.viewer_user)

        with patch(
            "products.workflows.backend.presentation.views.hog_flow.fetch_app_metric_totals_by_source",
            return_value={
                str(self.hog_flow.id): {"succeeded": 3, "failed": 1},
                str(hidden.id): {"succeeded": 5, "failed": 2},
            },
        ):
            response = self.client.get(f"{self._list_url()}/metrics/global/")

        assert response.status_code == status.HTTP_200_OK, response.json()
        assert response.json() == [{"workflow_id": str(self.hog_flow.id), "succeeded": 3, "failed": 1}]

    def test_bulk_delete_only_deletes_editable_workflows(self):
        # Bulk delete must enforce object-level editor access, exactly like the single destroy path — not
        # mere visibility. A resource-level editor with an object override below editor keeps the workflow.
        archived_ok = self._create_workflow(name="archived_ok", state=HogFlow.State.ARCHIVED)
        archived_denied = self._create_workflow(name="archived_denied", state=HogFlow.State.ARCHIVED)
        archived_viewer = self._create_workflow(name="archived_viewer", state=HogFlow.State.ARCHIVED)
        self._create_access_control(self.editor_user, access_level="editor")
        self._create_access_control(self.editor_user, resource_id=str(archived_denied.id), access_level="none")
        # Visible but not editable: an object-specific viewer override must block deletion even though the
        # caller has resource-level editor access.
        self._create_access_control(self.editor_user, resource_id=str(archived_viewer.id), access_level="viewer")
        self.client.force_login(self.editor_user)

        response = self.client.post(
            f"{self._list_url()}/bulk_delete",
            data={"ids": [str(archived_ok.id), str(archived_denied.id), str(archived_viewer.id)]},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, getattr(response, "data", response.content))
        self.assertEqual(response.json()["deleted"], 1)
        self.assertFalse(HogFlow.objects.filter(id=archived_ok.id).exists())
        self.assertTrue(HogFlow.objects.filter(id=archived_denied.id).exists())
        self.assertTrue(HogFlow.objects.filter(id=archived_viewer.id).exists())

    def test_user_blast_radius_requires_resource_level_access(self):
        # user_blast_radius is detail=False, so AccessControlPermission falls back to "access to any one
        # workflow". A viewer grant on a single workflow must not unlock the project-wide audience count:
        # the action requires resource-level workflow access.
        self._create_project_default(access_level="none")
        self._create_access_control(self.no_access_user, resource_id=str(self.hog_flow.id), access_level="viewer")
        self.client.force_login(self.no_access_user)

        response = self.client.post(
            f"{self._list_url()}/user_blast_radius",
            data={"filters": {"properties": []}},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN, getattr(response, "data", response.content))

    def test_org_admin_bypasses_object_level_denial(self):
        # self.user is the organization owner; object-level denials never apply to org admins.
        self._create_access_control(self.user, resource_id=str(self.hog_flow.id), access_level="none")
        self.client.force_login(self.user)
        self.assertEqual(self.client.get(self._detail_url()).status_code, status.HTTP_200_OK)

    def test_no_enforcement_without_access_control_feature(self):
        # Drop the entitlement — access control rows become inert and ordinary members regain access.
        self.organization.available_product_features = []
        self.organization.save()
        self._create_access_control(self.no_access_user, resource_id=str(self.hog_flow.id), access_level="none")
        self.client.force_login(self.no_access_user)
        self.assertEqual(self.client.get(self._detail_url()).status_code, status.HTTP_200_OK)

    def test_deleted_flow_cancel_requires_resource_level_editor(self):
        # A deleted flow has no row, so the cancel fallback can't run the per-object check.
        # A member whose editor access came only from a per-object grant must not be able to
        # cancel a different (deleted) flow's runs by UUID.
        other_flow = self._create_workflow(name="deleted_workflow")
        deleted_id = str(other_flow.id)
        other_flow.delete()

        self._create_project_default(access_level="none")
        self._create_access_control(self.editor_user, resource_id=str(self.hog_flow.id), access_level="editor")
        self.client.force_login(self.editor_user)

        with patch(CANCEL_PROXY) as mock_cancel:
            response = self.client.post(
                f"{self._detail_url(deleted_id)}/invocations/cancel/", data={"all": True}, format="json"
            )

        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)
        mock_cancel.assert_not_called()

    def test_deleted_flow_cancel_allowed_with_resource_level_editor(self):
        other_flow = self._create_workflow(name="deleted_workflow")
        deleted_id = str(other_flow.id)
        other_flow.delete()

        self._create_project_default(access_level="editor")
        self.client.force_login(self.editor_user)

        with patch(
            CANCEL_PROXY,
            return_value=MagicMock(status_code=200, json=lambda: {"marked": 1, "remaining": 0, "done": True}),
        ) as mock_cancel:
            response = self.client.post(
                f"{self._detail_url(deleted_id)}/invocations/cancel/", data={"all": True}, format="json"
            )

        self.assertEqual(response.status_code, status.HTTP_200_OK, getattr(response, "data", response.content))
        mock_cancel.assert_called_once()

    @parameterized.expand(
        [
            ("unsaved_one_workflow_grant_real_test", "unsaved", "one_workflow", False, status.HTTP_403_FORBIDDEN, []),
            ("unsaved_one_workflow_grant_mocked_test", "unsaved", "one_workflow", True, status.HTTP_200_OK, [True]),
            ("unsaved_project_editor_real_test", "unsaved", "project", False, status.HTTP_200_OK, [False]),
            ("saved_one_workflow_grant_real_test", "saved", "one_workflow", False, status.HTTP_200_OK, [False]),
        ]
    )
    def test_real_tests_of_unsaved_workflows_need_project_wide_editor_access(
        self, _label, workflow, grant, mocked, expected_status, expected_forwarded_modes
    ):
        self._create_project_default(access_level="none")
        self._create_access_control(
            self.editor_user,
            resource_id=str(self.hog_flow.id) if grant == "one_workflow" else None,
            access_level="editor",
        )
        self.client.force_login(self.editor_user)
        workflow_id = str(self.hog_flow.id) if workflow == "saved" else "new"
        forwarded_modes: list[bool] = []

        def executor(request: Any) -> tuple[int, dict, str]:
            forwarded_modes.append(json.loads(request.body)["mock_async_functions"])
            return 200, {}, json.dumps({"status": "success"})

        with responses.RequestsMock(assert_all_requests_are_fired=False) as cdp:
            cdp.add_callback(
                responses.POST,
                f"{settings.CDP_API_URL}/api/projects/{self.team.id}/hog_flows/{workflow_id}/invocations",
                callback=executor,
                content_type="application/json",
            )
            response = self.client.post(
                f"{self._detail_url(workflow_id)}/invocations/",
                data={
                    "configuration": {
                        "name": "new_workflow",
                        "actions": [TRIGGER_ACTION, EXIT_ACTION],
                        "edges": [{"from": TRIGGER_ACTION["id"], "to": EXIT_ACTION["id"], "type": "continue"}],
                    },
                    "globals": {"event": {"event": "$pageview", "distinct_id": "person-1", "properties": {}}},
                    "mock_async_functions": mocked,
                },
                format="json",
            )

        self.assertEqual(response.status_code, expected_status, response.json())
        self.assertEqual(forwarded_modes, expected_forwarded_modes)
        self.assertEqual(
            ActivityLog.objects.filter(team_id=self.team.id, scope="HogFlow", activity="tested").count(),
            expected_forwarded_modes.count(False),
        )
