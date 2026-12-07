from datetime import timedelta
from uuid import UUID, uuid4

from posthog.test.base import APIBaseTest
from unittest.mock import patch

from django.test import override_settings
from django.utils import timezone

from posthog.api.workflow_mcp_calls import WorkflowMCPAuthentication
from posthog.jwt import PosthogJwtAudience, encode_jwt
from posthog.test.authentication_checks import covers_authentication

from products.workflows.backend.models import HogFlow, WorkflowStepResult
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

    def test_a_late_completion_cannot_replace_the_first_result(self):
        def complete_before_reply(*args):
            workflow_results = WorkflowStepResult.objects.for_team(self.team.pk)
            workflow_results.filter(workflow=self.flow, dispatch_key=self.body["key"]).update(
                status="succeeded", result={"content": [{"type": "text", "text": "first"}]}
            )
            return {"content": [{"type": "text", "text": "late"}]}

        args = PosthogJwtAudience.WORKFLOW_MCP_TOOL, "fixture-mcp"
        with patch(
            "products.mcp_store.backend.facade.api.call_workflow_tool", side_effect=complete_before_reply
        ) as call:
            response = self.post("workflow_mcp_calls", self.body, *args)
            assert response.status_code == 200
            assert response.json()["tool_result"] == {"content": [{"type": "text", "text": "first"}]}
            assert self.post("workflow_mcp_calls", self.body, *args).json() == response.json()
            call.assert_called_once()

    def test_a_retry_never_dispatches_a_call_with_an_unknown_outcome(self):
        args = PosthogJwtAudience.WORKFLOW_MCP_TOOL, "fixture-mcp"
        tool = "products.mcp_store.backend.facade.api.call_workflow_tool"
        with patch(tool, side_effect=RuntimeError("upstream client bug")) as call:
            first = self.post("workflow_mcp_calls", self.body, *args)
            assert first.status_code == 422, first.content
            assert self.post("workflow_mcp_calls", self.body, *args).json() == first.json()
            assert call.call_count == 1

        abandoned = {**self.body, "key": f"{uuid4()}:lookup:0"}
        receipt = WorkflowStepResult.objects.for_team(self.team.pk).create(
            team_id=self.team.pk,
            workflow=self.flow,
            invocation_id=UUID(abandoned["key"][:36]),
            dispatch_key=abandoned["key"],
            step="lookup",
        )
        with patch(tool, return_value={"content": [{"type": "text", "text": "blue"}]}) as call:
            assert self.post("workflow_mcp_calls", abandoned, *args).status_code == 409
            WorkflowStepResult.objects.for_team(self.team.pk).filter(pk=receipt.pk).update(
                created_at=timezone.now() - timedelta(minutes=10)
            )
            retried = self.post("workflow_mcp_calls", abandoned, *args)
            assert retried.status_code == 409, retried.content
            assert retried.json() == {"detail": "This call was already dispatched and its outcome is unknown."}
            call.assert_not_called()

    @covers_authentication(WorkflowStepResultAuthentication)
    def test_result_token_cannot_dispatch_a_tool(self):
        args = PosthogJwtAudience.WORKFLOW_STEP_RESULT, "fixture-result"
        assert self.post("workflow_step_results", {"key": self.body["key"], "value": False}, *args).status_code == 204
        assert self.post("workflow_mcp_calls", self.body, *args).status_code in (401, 403)
