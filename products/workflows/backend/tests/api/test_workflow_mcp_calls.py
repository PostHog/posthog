from datetime import timedelta
from uuid import UUID, uuid4

from posthog.test.base import APIBaseTest
from unittest.mock import patch

from django.test import override_settings

from posthog.api.workflow_mcp_calls import WorkflowMCPAuthentication
from posthog.jwt import PosthogJwtAudience, encode_jwt
from posthog.test.authentication_checks import covers_authentication

from products.workflows.backend.models import HogFlow
from products.workflows.backend.presentation.views.workflow_mcp_calls import WorkflowStepResultAuthentication


@override_settings(WORKFLOW_MCP_TOOL_JWT_SECRETS=["fixture-mcp"], WORKFLOW_STEP_RESULT_JWT_SECRETS=["fixture-result"])
class TestWorkflowToolStep(APIBaseTest):
    def setUp(self):
        super().setUp()
        self.client.logout()
        self.server = str(uuid4())
        self.flow = HogFlow.objects.create(
            team=self.team,
            status="active",
            created_by=self.user,
            record_step_results=True,
            actions=[
                {
                    "id": "lookup",
                    "type": "function",
                    "config": {
                        "template_id": "template-posthog-call-mcp-tool",
                        "inputs": {"server": {"value": self.server}, "tool": {"value": "lookup"}},
                    },
                }
            ],
        )
        self.body = {
            "key": f"{uuid4()}:lookup:0",
            "server": self.server,
            "tool": "lookup",
            "arguments": {"term": "blue"},
        }

    def post(self, path, body, audience, secret):
        token = encode_jwt(
            {"team_id": self.team.id, "hog_flow_id": str(self.flow.id)},
            timedelta(minutes=1),
            audience,
            signing_key=secret,
        )
        return self.client.post(
            f"/api/projects/{self.team.id}/{path}/", body, format="json", HTTP_AUTHORIZATION=f"Bearer {token}"
        )

    @covers_authentication(WorkflowMCPAuthentication)
    def test_retry_returns_the_first_result(self):
        def dispatch(body):
            return self.post("workflow_mcp_calls", body, PosthogJwtAudience.WORKFLOW_MCP_TOOL, "fixture-mcp")

        with patch(
            "products.mcp_store.backend.facade.api.call_workflow_tool",
            return_value={"content": [{"type": "text", "text": "blue"}]},
        ) as call:
            assert dispatch({**self.body, "tool": "different"}).status_code == 403
            first = dispatch(self.body)
            assert first.status_code == 200, first.content
            assert dispatch(self.body).json() == first.json()
            call.assert_called_once_with(self.team.id, UUID(self.server), "lookup", {"term": "blue"})

    @covers_authentication(WorkflowStepResultAuthentication)
    def test_result_token_cannot_dispatch_a_tool(self):
        args = PosthogJwtAudience.WORKFLOW_STEP_RESULT, "fixture-result"
        assert self.post("workflow_step_results", {"key": self.body["key"], "value": False}, *args).status_code == 204
        assert self.post("workflow_mcp_calls", self.body, *args).status_code in (401, 403)
