from typing import Any

from drf_spectacular.utils import OpenApiResponse, extend_schema, extend_schema_serializer
from rest_framework import serializers, status, viewsets
from rest_framework.exceptions import NotFound, PermissionDenied, ValidationError
from rest_framework.request import Request
from rest_framework.response import Response

from posthog.api.routing import TeamAndOrgViewSetMixin
from posthog.integrations import IntegrationKind, IntegrationRecord
from posthog.integrations.fields import IntegrationReferenceField
from posthog.permissions import is_service_auth, request_subject
from posthog.rate_limit import TicketIssueTrackerBurstThrottle, TicketIssueTrackerSustainedThrottle

from products.authorization.backend.facade import api as authorization
from products.authorization.backend.facade.contracts import Resource
from products.authorization.backend.facade.enums import Action, ResourceType
from products.session_replay.backend.facade import api, contracts


class SessionRecordingExternalReferenceIntegrationSerializer(serializers.Serializer):
    """Read-only serializer for Integration info embedded in external references"""

    id = serializers.IntegerField(read_only=True, help_text="The integration's id.")
    kind = serializers.CharField(read_only=True, help_text="The provider of the integration, for example 'github'.")
    display_name = serializers.CharField(read_only=True, help_text="The integration's name as shown in PostHog.")


@extend_schema_serializer(component_name="SessionRecordingExternalRef")
class SessionRecordingExternalReferenceSerializer(serializers.Serializer):
    """An issue in an external tracker that links to a session recording."""

    id = serializers.UUIDField(read_only=True, help_text="The link's id.")
    integration = SessionRecordingExternalReferenceIntegrationSerializer(
        read_only=True,
        allow_null=True,
        help_text="The issue tracker integration, or null when it was removed.",
    )
    external_url = serializers.CharField(read_only=True, help_text="The issue's URL in the tracker.")
    title = serializers.CharField(read_only=True, help_text="The issue's title.")
    issue_id = serializers.CharField(read_only=True, help_text="The issue's id in the tracker, for example POST-123.")
    metadata = serializers.DictField(
        child=serializers.CharField(),
        read_only=True,
        help_text="Provider details: the repository for GitHub, the project for Jira.",
    )


class SessionRecordingExternalReferenceCreateSerializer(serializers.Serializer):
    integration_id = IntegrationReferenceField(
        kinds=[IntegrationKind.LINEAR, IntegrationKind.GITHUB, IntegrationKind.GITLAB, IntegrationKind.JIRA],
        help_text="The id of a Linear, GitHub, GitLab or Jira integration of this project.",
    )
    session_recording_id = serializers.CharField(help_text="The session id of the recording to link.")
    config = serializers.JSONField(
        help_text="The issue to create, in the provider's shape: a title and a description or body, plus the "
        "repository (GitHub), team (Linear) or project_key (Jira). A timestamp in seconds links the issue to "
        "that moment of the recording."
    )


class SessionRecordingExternalReferenceViewSet(TeamAndOrgViewSetMixin, viewsets.GenericViewSet):
    """Create issues in Linear, GitHub, GitLab or Jira that link to a session recording."""

    scope_object = "INTERNAL"
    queryset = None
    serializer_class = SessionRecordingExternalReferenceCreateSerializer
    # Creating an issue spends the integration's provider quota, and the default throttles skip session users.
    throttle_classes = [TicketIssueTrackerBurstThrottle, TicketIssueTrackerSustainedThrottle]

    @extend_schema(
        request=SessionRecordingExternalReferenceCreateSerializer,
        responses={
            201: OpenApiResponse(response=SessionRecordingExternalReferenceSerializer),
            400: OpenApiResponse(description="The integration or the tracker refused the issue."),
            403: OpenApiResponse(description="The caller may not view the recording or use the integration."),
            404: OpenApiResponse(description="This project has no recording with that session id."),
        },
    )
    def create(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        payload = SessionRecordingExternalReferenceCreateSerializer(
            data=request.data, context=self.get_serializer_context()
        )
        payload.is_valid(raise_exception=True)
        data = payload.validated_data
        session_id: str = data["session_recording_id"]
        integration: IntegrationRecord = data["integration_id"]
        self._check_access(request, session_id, integration)
        try:
            reference = api.create_external_reference(
                team_id=self.team_id,
                session_id=session_id,
                integration_id=integration.id,
                config=data["config"],
            )
        except contracts.ExternalReferenceRejectedError as rejected:
            raise ValidationError(str(rejected))
        except contracts.RecordingNotFoundError:
            raise NotFound("Recording not found.")
        return Response(SessionRecordingExternalReferenceSerializer(reference).data, status=status.HTTP_201_CREATED)

    def _check_access(self, request: Request, session_id: str, integration: IntegrationRecord) -> None:
        # Project access says nothing about one recording or one integration, and a member can be denied either.
        if not api.recording_access_satisfied(self.team_id, session_id, None, "viewer"):
            raise PermissionDenied("You do not have access to this recording.")
        resource = Resource(
            type=ResourceType.INTEGRATION,
            id=str(integration.id),
            project_id=integration.team_id,
            created_by_id=integration.created_by_id,
        )
        if not is_service_auth(request) and not authorization.check(
            resource=resource, action=Action.VIEW, subject=request_subject(request)
        ):
            raise PermissionDenied("You do not have access to this integration.")
        # A row can outlive its recording, so ask ClickHouse even when the row exists.
        if not api.batch_session_exists(self.team, [session_id]).get(session_id, False):
            raise NotFound("Recording not found.")
