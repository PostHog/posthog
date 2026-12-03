from typing import Any
from uuid import UUID

from drf_spectacular.utils import extend_schema
from rest_framework import serializers, viewsets
from rest_framework.permissions import IsAuthenticated
from rest_framework.request import Request
from rest_framework.response import Response

from posthog.jwt import PosthogJwtAudience
from posthog.scoped_service_jwt import ScopedServiceJwtPurpose

from products.workflows.backend.facade.step_results import publish_output
from products.workflows.backend.presentation.views.workflow_step_auth import WorkflowStepJWTAuthentication


class WorkflowStepResultAuthentication(WorkflowStepJWTAuthentication):
    purpose = ScopedServiceJwtPurpose(
        audience=PosthogJwtAudience.WORKFLOW_STEP_RESULT, settings_name="WORKFLOW_STEP_RESULT_JWT_SECRETS"
    )


class StepOutputInput(serializers.Serializer):
    key = serializers.RegexField(r"^[0-9a-fA-F-]{36}:.+:[0-9]+(?:\.r[0-9]+)?$", max_length=256)
    value = serializers.JSONField(allow_null=True)


@extend_schema(exclude=True)
class WorkflowStepResultViewSet(viewsets.GenericViewSet):
    authentication_classes = [WorkflowStepResultAuthentication]
    permission_classes = [IsAuthenticated]
    serializer_class = StepOutputInput

    def create(self, request: Request, **kwargs: Any) -> Response:
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        fields = serializer.validated_data
        team_id = request.user.current_team_id
        key = fields["key"]
        run, _ = key.split(":", 1)
        try:
            UUID(run)
        except ValueError:
            raise serializers.ValidationError("Invalid invocation identifier.")
        if not publish_output(team_id, request.auth, key, fields["value"]):
            return Response(status=404)
        return Response(status=204)
