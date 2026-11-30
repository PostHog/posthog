from typing import Any, cast

from posthog.test.base import APIBaseTest

from django.test import override_settings

from parameterized import parameterized
from rest_framework.viewsets import ViewSetMixin

from posthog.permissions import CloudOnlyPermission

from products.workflows.backend.routes import register_routes

PLUGIN_SERVER_CALLBACKS = {
    "WorkflowTaskViewSet",
    "WorkflowScoutRunViewSet",
    "WorkflowClassificationViewSet",
    "WorkflowVisionRequestViewSet",
    "WorkflowStaticCohortMemberViewSet",
    "WorkflowMessageOptOutViewSet",
}


class _RouteCollector:
    def __init__(self) -> None:
        self.projects = self
        self.root = self
        self.viewsets: list[type[ViewSetMixin]] = []

    def register(self, _prefix: str, viewset: type[ViewSetMixin], _basename: str, *_parents: Any) -> "_RouteCollector":
        self.viewsets.append(viewset)
        return self


class TestWorkflowsCloudOnly(APIBaseTest):
    @parameterized.expand(
        [
            ("us_cloud", "US", False, 200),
            ("eu_cloud", "EU", False, 200),
            ("local_dev", None, True, 200),
            ("self_hosted", None, False, 403),
        ]
    )
    def test_workflows_api_refuses_self_hosted_installs(
        self, _name: str, cloud_deployment: str | None, debug: bool, expected_status: int
    ) -> None:
        with override_settings(CLOUD_DEPLOYMENT=cloud_deployment, DEBUG=debug, TEST=False):
            response = self.client.get(f"/api/projects/{self.team.id}/hog_flows/")

        assert response.status_code == expected_status, response.json()
        if expected_status == 403:
            assert response.json()["detail"] == "Workflows is only available on PostHog Cloud."

    def test_public_templates_refuse_anonymous_callers_on_self_hosted_installs(self) -> None:
        self.client.logout()

        with override_settings(CLOUD_DEPLOYMENT=None, DEBUG=False, TEST=False):
            response = self.client.get("/api/public_hog_flow_templates/")

        assert response.status_code == 403, response.json()
        assert response.json()["detail"] == "Workflows is only available on PostHog Cloud."

    def test_every_management_viewset_is_cloud_only(self) -> None:
        routes = _RouteCollector()
        register_routes(cast(Any, routes))

        ungated = {
            viewset.__name__
            for viewset in routes.viewsets
            if not any(issubclass(permission, CloudOnlyPermission) for permission in viewset.permission_classes)
        }

        assert ungated == PLUGIN_SERVER_CALLBACKS
