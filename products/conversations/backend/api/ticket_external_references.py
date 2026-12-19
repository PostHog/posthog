"""Ticket actions that link issues in GitHub, GitLab, Linear and Jira to a support ticket."""

from typing import TYPE_CHECKING, Any

from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiParameter, OpenApiResponse, extend_schema
from rest_framework import (
    serializers,
    status as drf_status,
    viewsets,
)
from rest_framework.decorators import action
from rest_framework.exceptions import PermissionDenied
from rest_framework.request import Request
from rest_framework.response import Response

from posthog.event_usage import report_user_action
from posthog.exceptions_capture import capture_exception
from posthog.integrations import IntegrationRecord
from posthog.permissions import is_service_auth, request_subject
from posthog.rate_limit import TicketIssueTrackerBurstThrottle, TicketIssueTrackerSustainedThrottle

from products.authorization.backend.facade import api as authorization
from products.authorization.backend.facade.contracts import Resource
from products.authorization.backend.facade.enums import Action, ResourceType
from products.conversations.backend.models import Ticket, TicketExternalReference
from products.conversations.backend.services.external_issues import (
    ExternalIssueError,
    create_external_issue,
    get_issue_tracker_integration,
    link_external_issue,
    list_ticket_external_references,
    search_external_issues,
    unlink_external_issue,
)

if TYPE_CHECKING:
    from rest_framework.throttling import BaseThrottle

    from posthog.models import Team

# Tracker data reaches well beyond support tickets, so a token also needs read access to integrations.
_REQUIRED_SCOPES = {
    "external_issue_search": ["ticket:read", "integration:read"],
    "create_external_reference": ["ticket:write", "integration:read"],
}
_THROTTLED_ACTIONS = {"external_issue_search", "create_external_reference"}

_TICKET_ID_PARAM = OpenApiParameter(
    name="id",
    type=OpenApiTypes.STR,
    location=OpenApiParameter.PATH,
    description="The ticket's UUID or its numeric ticket number.",
)
_REFERENCE_ID_PARAM = OpenApiParameter(
    name="reference_id",
    type=OpenApiTypes.UUID,
    location=OpenApiParameter.PATH,
    description="The UUID of the linked issue, as returned by the list of linked issues.",
)


class TicketExternalReferenceErrorSerializer(serializers.Serializer):
    detail = serializers.CharField(help_text="Why the request failed.")


class TicketExternalReferenceSerializer(serializers.ModelSerializer):
    id = serializers.UUIDField(read_only=True, help_text="UUID of the link between the ticket and the issue.")
    provider = serializers.ChoiceField(
        choices=TicketExternalReference.Provider.choices, read_only=True, help_text="The tracker the issue is in."
    )
    external_id = serializers.CharField(
        read_only=True, help_text="The issue's identifier in the tracker, such as 'repo#123', 'ENG-42' or 'PROJ-7'."
    )
    url = serializers.URLField(read_only=True, help_text="Link to the issue in the tracker.")
    title = serializers.CharField(read_only=True, help_text="The issue title when it was linked. Can be empty.")
    created_at = serializers.DateTimeField(read_only=True, help_text="When the issue was linked to the ticket.")

    class Meta:
        model = TicketExternalReference
        fields = ["id", "provider", "external_id", "url", "title", "created_at"]
        read_only_fields = fields


class ExternalIssueIdentifiersSerializer(serializers.Serializer):
    repository = serializers.CharField(
        required=False, max_length=100, help_text="GitHub only: the repository name, without the owner."
    )
    number = serializers.IntegerField(required=False, min_value=1, help_text="GitHub only: the issue number.")
    issue_id = serializers.IntegerField(
        required=False, min_value=1, help_text="GitLab only: the issue's number in the project (iid)."
    )
    id = serializers.CharField(
        required=False, max_length=100, help_text="Linear only: the issue identifier, such as 'ENG-42'."
    )
    key = serializers.CharField(required=False, max_length=100, help_text="Jira only: the issue key, such as 'PROJ-7'.")


class ExternalIssueCreateConfigSerializer(serializers.Serializer):
    title = serializers.CharField(max_length=500, help_text="Title (Jira: summary) of the new issue.")
    body = serializers.CharField(
        required=False,
        allow_blank=True,
        max_length=20000,
        help_text="GitHub and GitLab: the issue body in markdown. A link back to the ticket is added to it.",
    )
    description = serializers.CharField(
        required=False,
        allow_blank=True,
        max_length=20000,
        help_text="Linear and Jira: the issue description. Jira gets a link back to the ticket in it; "
        "Linear gets the link as an attachment.",
    )
    repository = serializers.CharField(
        required=False,
        max_length=100,
        help_text="GitHub only: the repository name to create the issue in, without the owner.",
    )
    team_id = serializers.CharField(required=False, max_length=100, help_text="Linear only: the ID of the Linear team.")
    project_key = serializers.CharField(
        required=False, max_length=100, help_text="Jira only: the key of the Jira project."
    )


class TicketExternalReferenceCreateRequestSerializer(serializers.Serializer):
    integration_id = serializers.IntegerField(
        help_text="ID of the project's GitHub, GitLab, Linear or Jira integration to use."
    )
    new_issue = ExternalIssueCreateConfigSerializer(
        required=False,
        help_text="Create a new issue with these fields. Send either new_issue or existing_issue, not both.",
    )
    existing_issue = ExternalIssueIdentifiersSerializer(
        required=False,
        help_text="Link an issue that already exists, identified by these fields. "
        "Send either new_issue or existing_issue, not both.",
    )
    title = serializers.CharField(
        required=False,
        allow_blank=True,
        max_length=500,
        help_text="With existing_issue: the issue title to show on the ticket.",
    )

    def validate(self, attrs: dict[str, Any]) -> dict[str, Any]:
        if ("new_issue" in attrs) == ("existing_issue" in attrs):
            raise serializers.ValidationError("Send either new_issue or existing_issue.")
        return attrs


class ExternalIssueSearchQuerySerializer(serializers.Serializer):
    integration_id = serializers.IntegerField(help_text="ID of the integration to search.")
    search = serializers.CharField(
        required=False,
        allow_blank=True,
        default="",
        max_length=200,
        help_text="Text or issue identifier to search for.",
    )
    repository = serializers.CharField(
        required=False,
        max_length=100,
        help_text="GitHub only, and required there: the repository name to search, without the owner.",
    )


class ExternalIssueSearchResultSerializer(serializers.Serializer):
    id = serializers.CharField(help_text="The issue's identifier in the tracker.")
    title = serializers.CharField(help_text="The issue title.")
    url = serializers.CharField(allow_blank=True, help_text="Link to the issue in the tracker.")
    external_context = ExternalIssueIdentifiersSerializer(help_text="Pass this as existing_issue to link the issue.")


class ExternalIssueSearchResponseSerializer(serializers.Serializer):
    results = ExternalIssueSearchResultSerializer(many=True, help_text="Matching issues, best match first.")


class TicketExternalReferenceActionsMixin(viewsets.GenericViewSet):
    """Mixed into TicketViewSet, so every action checks access to the ticket the same way."""

    if TYPE_CHECKING:

        @property
        def team(self) -> Team: ...

    def dangerously_get_required_scopes(self, request: Request, view: Any) -> list[str] | None:
        scopes = _REQUIRED_SCOPES.get(self.action)
        if scopes:
            return scopes
        inherited = getattr(super(), "dangerously_get_required_scopes", None)
        return inherited(request, view) if inherited else None

    def get_throttles(self) -> list["BaseThrottle"]:
        throttles = list(super().get_throttles())
        if self.action in _THROTTLED_ACTIONS:
            throttles += [TicketIssueTrackerBurstThrottle(), TicketIssueTrackerSustainedThrottle()]
        return throttles

    def _usable_integration(self, request: Request, integration_id: int) -> IntegrationRecord:
        integration = get_issue_tracker_integration(self.team.id, integration_id)
        # The ticket permission says nothing about the integration, and a member can be denied one.
        # Built from the record, not the model, so it works with either integrations storage backend.
        resource = Resource(
            type=ResourceType.INTEGRATION,
            id=str(integration.id),
            project_id=integration.team_id,
            created_by_id=integration.created_by_id,
        )
        if not is_service_auth(request) and not authorization.check(
            resource=resource,
            action=Action.VIEW,
            subject=request_subject(request),
        ):
            raise PermissionDenied("You do not have access to this integration.")
        return integration

    def _report_external_reference_action(
        self, request: Request, event: str, ticket: Ticket, reference: TicketExternalReference
    ) -> None:
        try:
            report_user_action(
                request.user,
                event,
                {"provider": reference.provider, "channel_source": ticket.channel_source},
                team=self.team,
                request=request,
            )
        except Exception as e:
            capture_exception(e, {"ticket_id": str(ticket.id)})

    @extend_schema(
        parameters=[_TICKET_ID_PARAM],
        responses={200: TicketExternalReferenceSerializer(many=True)},
    )
    @action(detail=True, methods=["get"], url_path="external_references", pagination_class=None)
    def external_references(self, request: Request, **kwargs: str) -> Response:
        """List the GitHub, GitLab, Linear and Jira issues linked to a ticket, oldest first."""
        ticket = self.get_object()
        references = list_ticket_external_references(ticket)
        return Response(TicketExternalReferenceSerializer(references, many=True).data)

    @extend_schema(
        parameters=[_TICKET_ID_PARAM],
        request=TicketExternalReferenceCreateRequestSerializer,
        responses={
            200: OpenApiResponse(
                response=TicketExternalReferenceSerializer, description="The issue was already linked to the ticket."
            ),
            201: TicketExternalReferenceSerializer,
            400: OpenApiResponse(response=TicketExternalReferenceErrorSerializer),
            403: OpenApiResponse(response=TicketExternalReferenceErrorSerializer),
        },
    )
    @external_references.mapping.post
    def create_external_reference(self, request: Request, **kwargs: str) -> Response:
        """Create a new issue in a tracker and link it to the ticket, or link an issue that already exists.

        A new issue gets a link back to the ticket. Customer messages are not copied into the issue.
        """
        ticket = self.get_object()
        serializer = TicketExternalReferenceCreateRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        user = request.user if request.user.is_authenticated else None

        try:
            integration = self._usable_integration(request, data["integration_id"])
            if "new_issue" in data:
                reference = create_external_issue(
                    ticket=ticket, integration=integration, config=data["new_issue"], user=user
                )
                created, event = True, "support ticket issue created"
            else:
                reference, created = link_external_issue(
                    ticket=ticket,
                    integration=integration,
                    external_context=data["existing_issue"],
                    title=data.get("title"),
                    user=user,
                )
                event = "support ticket issue linked"
        except ExternalIssueError as e:
            return Response({"detail": str(e)}, status=drf_status.HTTP_400_BAD_REQUEST)

        if created:
            self._report_external_reference_action(request, event, ticket, reference)
        return Response(
            TicketExternalReferenceSerializer(reference).data,
            status=drf_status.HTTP_201_CREATED if created else drf_status.HTTP_200_OK,
        )

    @extend_schema(
        parameters=[_TICKET_ID_PARAM, _REFERENCE_ID_PARAM],
        responses={
            204: OpenApiResponse(description="The issue is no longer linked to the ticket."),
            404: OpenApiResponse(response=TicketExternalReferenceErrorSerializer),
        },
    )
    @action(
        detail=True,
        methods=["delete"],
        url_path=r"external_references/(?P<reference_id>[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})",
        pagination_class=None,
    )
    def delete_external_reference(self, request: Request, reference_id: str, **kwargs: str) -> Response:
        """Unlink an issue from the ticket. The issue in the tracker is not changed."""
        ticket = self.get_object()
        reference = unlink_external_issue(ticket=ticket, reference_id=reference_id)
        if reference is None:
            return Response({"detail": "Linked issue not found."}, status=drf_status.HTTP_404_NOT_FOUND)
        self._report_external_reference_action(request, "support ticket issue unlinked", ticket, reference)
        return Response(status=drf_status.HTTP_204_NO_CONTENT)

    @extend_schema(
        parameters=[ExternalIssueSearchQuerySerializer],
        responses={
            200: ExternalIssueSearchResponseSerializer,
            400: OpenApiResponse(response=TicketExternalReferenceErrorSerializer),
            403: OpenApiResponse(response=TicketExternalReferenceErrorSerializer),
        },
    )
    @action(detail=False, methods=["get"], url_path="external_issue_search", pagination_class=None)
    def external_issue_search(self, request: Request, **kwargs: str) -> Response:
        """Search a GitHub, GitLab, Linear or Jira integration for issues to link to a ticket."""
        query = ExternalIssueSearchQuerySerializer(data=request.query_params)
        query.is_valid(raise_exception=True)
        params = query.validated_data
        try:
            results = search_external_issues(
                integration=self._usable_integration(request, params["integration_id"]),
                search=params["search"],
                repository=params.get("repository"),
            )
        except ExternalIssueError as e:
            return Response({"detail": str(e)}, status=drf_status.HTTP_400_BAD_REQUEST)
        return Response(ExternalIssueSearchResponseSerializer({"results": results}).data)
