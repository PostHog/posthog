import json
from typing import Any

from drf_spectacular.utils import extend_schema
from rest_framework import serializers, viewsets
from rest_framework.permissions import IsAuthenticated
from rest_framework.request import Request
from rest_framework.response import Response

from posthog.api.workflow_step_auth import WorkflowStepJWTAuthentication
from posthog.exceptions_capture import capture_exception
from posthog.jwt import PosthogJwtAudience
from posthog.scoped_service_jwt import ScopedServiceJwtPurpose

from products.mcp_store.backend.facade import api as mcp_store
from products.workflows.backend.facade.step_results import finish_tool_call, prepare_tool_call


class WorkflowMCPAuthentication(WorkflowStepJWTAuthentication):
    purpose = ScopedServiceJwtPurpose(
        audience=PosthogJwtAudience.WORKFLOW_MCP_TOOL, settings_name="WORKFLOW_MCP_TOOL_JWT_SECRETS"
    )


class WorkflowMCPInput(serializers.Serializer):
    server = serializers.UUIDField()
    tool = serializers.CharField(max_length=256)
    arguments = serializers.DictField()
    key = serializers.RegexField(r"^[0-9a-fA-F-]{36}:.+:[0-9]+(?:\.r[0-9]+)?$", max_length=256)


@extend_schema(exclude=True)
class WorkflowMCPCallViewSet(viewsets.GenericViewSet):
    authentication_classes = [WorkflowMCPAuthentication]
    permission_classes = [IsAuthenticated]
    serializer_class = WorkflowMCPInput

    def create(self, request: Request, **kwargs: Any) -> Response:
        data = self.get_serializer(data=request.data)
        data.is_valid(raise_exception=True)
        fields = data.validated_data
        team_id = request.user.current_team_id
        prepared = prepare_tool_call(team_id, request.auth, fields["key"], fields["server"], fields["tool"])
        if prepared.receipt_id is None:
            return Response(prepared.payload, status=prepared.status)
        try:
            output = mcp_store.call_workflow_tool(team_id, fields["server"], fields["tool"], fields["arguments"])
            if len(json.dumps(output).encode()) > 1024 * 1024:
                raise mcp_store.ToolCallError("The MCP tool returned more than 1 MiB.")
            failed = bool(output.get("isError"))
        except (mcp_store.ToolCallError, mcp_store.ToolsFetchError) as exc:
            failed = True
            output = {"detail": str(exc)}
        except Exception as exc:
            capture_exception(exc)
            failed = True
            output = {"detail": "The MCP tool call failed with an unexpected error."}
        result = finish_tool_call(team_id, request.auth, prepared.receipt_id, failed, output)
        return Response(result.payload, status=result.status)
