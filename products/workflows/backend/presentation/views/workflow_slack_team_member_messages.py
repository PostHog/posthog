from typing import Any, cast

import structlog
from drf_spectacular.utils import OpenApiResponse, extend_schema
from rest_framework import serializers, status, viewsets
from rest_framework.permissions import IsAuthenticated
from rest_framework.request import Request
from rest_framework.response import Response

from posthog.auth import InternalAPIUser
from posthog.models import Team

from products.cdp.backend.facade import api as cdp_facade
from products.workflows.backend.facade.contracts import (
    TeamMemberSlackDm,
    TeamMemberSlackDmInFlight,
    TeamMemberSlackDmIntegrationNotFound,
    TeamMemberSlackDmLookupUnavailable,
    TeamMemberSlackDmUndeliverable,
)
from products.workflows.backend.facade.enums import TeamMemberSlackDmOutcome
from products.workflows.backend.facade.service_jwt import WORKFLOW_SLACK_DM_TEAM_MEMBER_PURPOSE
from products.workflows.backend.facade.slack_team_member_dm import (
    count_team_member_slack_dm_failure,
    send_team_member_slack_dm,
)
from products.workflows.backend.presentation.views.workflow_step_auth import WorkflowStepJWTAuthentication

SLACK_DM_TEAM_MEMBER_TEMPLATE_ID = "template-posthog-slack-dm-team-member"


logger = structlog.get_logger(__name__)


class WorkflowSlackTeamMemberMessageJWTAuthentication(WorkflowStepJWTAuthentication):
    purpose = WORKFLOW_SLACK_DM_TEAM_MEMBER_PURPOSE


class WorkflowSlackTeamMemberMessageRequestSerializer(serializers.Serializer):
    integration_id = serializers.IntegerField(
        min_value=1, help_text="ID of this project's Slack integration to send the message through."
    )
    recipient = serializers.CharField(
        max_length=320,
        allow_blank=True,
        help_text="Email address or PostHog user ID of the team member. Blank skips the step without a message.",
    )
    text = serializers.CharField(
        max_length=3000,
        help_text="Message text in Slack mrkdwn. Slack allows 3000 characters in one section.",
    )
    idempotency_key = serializers.CharField(
        max_length=500, help_text="Stable identity of this workflow step execution."
    )


class WorkflowSlackTeamMemberMessageResponseSerializer(serializers.Serializer):
    outcome = serializers.ChoiceField(
        choices=TeamMemberSlackDmOutcome.choices,
        required=False,
        help_text="`sent` when the team member got the message, `skipped` when the recipient was blank.",
    )
    detail = serializers.CharField(help_text="A short result message for the workflow log.")
    slack_user_id = serializers.CharField(
        required=False,
        allow_null=True,
        help_text="Slack member id that got the message. Null when nothing was sent.",
    )


class WorkflowSlackTeamMemberMessageViewSet(viewsets.GenericViewSet):
    """Send a Slack direct message to a PostHog team member, for the workflow's "Message team member on Slack" step.

    Authenticated by a scoped service JWT the plugin server mints, never by a user credential. The recipient
    comes from a workflow variable, so the send only goes to an active organization member who can access
    this project."""

    authentication_classes = [WorkflowSlackTeamMemberMessageJWTAuthentication]
    permission_classes = [IsAuthenticated]
    serializer_class = WorkflowSlackTeamMemberMessageRequestSerializer

    @extend_schema(
        request=WorkflowSlackTeamMemberMessageRequestSerializer,
        responses={
            200: WorkflowSlackTeamMemberMessageResponseSerializer,
            403: OpenApiResponse(
                response=WorkflowSlackTeamMemberMessageResponseSerializer,
                description="Messaging a team member on Slack is switched off for this project",
            ),
            404: OpenApiResponse(
                response=WorkflowSlackTeamMemberMessageResponseSerializer,
                description="The Slack integration doesn't exist in this project",
            ),
            409: OpenApiResponse(
                response=WorkflowSlackTeamMemberMessageResponseSerializer,
                description="Another attempt of this step is still sending. The caller retries.",
            ),
            422: OpenApiResponse(
                response=WorkflowSlackTeamMemberMessageResponseSerializer,
                description="The message can't reach the recipient",
            ),
            503: OpenApiResponse(
                response=WorkflowSlackTeamMemberMessageResponseSerializer,
                description="PostHog could not check the rollout flag, or Slack could not look up the team member, right now. Nothing was sent, so the caller retries.",
            ),
        },
        summary="Send a workflow Slack message to a team member",
    )
    def create(self, request: Request, **kwargs: Any) -> Response:
        # The team comes from the verified token, not the URL or body.
        team_id = cast(int, cast(InternalAPIUser, request.user).current_team_id)
        serializer = WorkflowSlackTeamMemberMessageRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        with structlog.contextvars.bound_contextvars(
            hog_flow_id=str(request.auth), step_dispatch_key=data["idempotency_key"]
        ):
            return _send(team_id, str(request.auth), data)


def _send(team_id: int, hog_flow_id: str, data: dict[str, Any]) -> Response:
    team = Team.objects.filter(id=team_id).first()
    try:
        available = team is not None and cdp_facade.is_hog_function_template_available(
            SLACK_DM_TEAM_MEMBER_TEMPLATE_ID, team, raise_when_unknown=True
        )
    except cdp_facade.HogFunctionTemplateAvailabilityUnknown:
        count_team_member_slack_dm_failure("flag_unavailable")
        logger.warning("slack_dm_team_member_flag_unavailable", team_id=team_id)
        return _respond(
            "PostHog could not check whether messaging a team member on Slack is on. Trying again.",
            status.HTTP_503_SERVICE_UNAVAILABLE,
        )
    if not available:
        return _respond("Messaging a team member on Slack is switched off for this project.", status.HTTP_403_FORBIDDEN)

    try:
        result = send_team_member_slack_dm(
            team_id=team_id,
            hog_flow_id=hog_flow_id,
            integration_id=data["integration_id"],
            message=TeamMemberSlackDm(recipient=data["recipient"], text=data["text"]),
            idempotency_key=data["idempotency_key"],
        )
    except TeamMemberSlackDmIntegrationNotFound:
        return _respond(
            "The Slack workspace connection no longer exists. Select a connected Slack workspace.",
            status.HTTP_404_NOT_FOUND,
        )
    except TeamMemberSlackDmInFlight:
        return _respond("This Slack message is already being sent. Trying again.", status.HTTP_409_CONFLICT)
    except TeamMemberSlackDmLookupUnavailable:
        return _respond(
            "Slack could not look up the team member right now. Trying again.", status.HTTP_503_SERVICE_UNAVAILABLE
        )
    except TeamMemberSlackDmUndeliverable as exc:
        return _respond(str(exc), status.HTTP_422_UNPROCESSABLE_ENTITY)

    return Response(WorkflowSlackTeamMemberMessageResponseSerializer(result).data)


def _respond(detail: str, http_status: int) -> Response:
    return Response(WorkflowSlackTeamMemberMessageResponseSerializer({"detail": detail}).data, status=http_status)
