from typing import Any, cast
from uuid import UUID

from drf_spectacular.utils import OpenApiResponse
from rest_framework import serializers, status, viewsets
from rest_framework.exceptions import NotFound, PermissionDenied
from rest_framework.request import Request
from rest_framework.response import Response

from posthog.api.mixins import validated_request
from posthog.api.routing import TeamAndOrgViewSetMixin
from posthog.helpers.impersonation import is_impersonated
from posthog.models import Team, User
from posthog.permissions import credential_admits_team, request_subject

from products.authorization.backend.facade import api as authorization
from products.authorization.backend.facade.contracts import Resource
from products.authorization.backend.facade.enums import Action
from products.feature_flags.backend.facade.replication import (
    REPLICATION_UNAVAILABLE_ERROR,
    ReplicationLink,
    create_replication_link,
    delete_replication_link,
    links_of_project,
    replication_enabled,
)


def can_view_linked_project(request: Request | None, project_id: int, organization_id: UUID) -> bool:
    """Whether the request may see another project of the organization, such as one that sends it flags or receives
    them. Both the user's access and the credential's project scope apply."""
    subject = request_subject(request) if request is not None else None
    return (
        subject is not None
        and credential_admits_team(request, project_id, organization_id)
        and authorization.check(resource=Resource.project(project_id), action=Action.VIEW, subject=subject)
    )


ADMIN_OF_BOTH_PROJECTS_ERROR = "You need admin access to both projects to link them."
ADMIN_TO_UNLINK_ERROR = "You need admin access to this project to remove the link."
PROJECT_NOT_FOUND_ERROR = "Project not found in this organization."
LINK_NOT_FOUND_ERROR = "Link not found."


class ReplicationLinkProjectSerializer(serializers.Serializer):
    id = serializers.IntegerField(help_text="ID of the project.")
    name = serializers.CharField(help_text="Name of the project.")


class FeatureFlagReplicationLinkSerializer(serializers.Serializer):
    id = serializers.IntegerField(read_only=True, help_text="ID of the link.")
    source_project = ReplicationLinkProjectSerializer(
        allow_null=True, help_text="The project that sends flags. Null when you can't access it."
    )
    target_project = ReplicationLinkProjectSerializer(
        allow_null=True, help_text="The project that receives flags. Null when you can't access it."
    )
    created_at = serializers.DateTimeField(read_only=True, help_text="When the projects were linked.")


class CreateFeatureFlagReplicationLinkSerializer(serializers.Serializer):
    target_project_id = serializers.IntegerField(
        help_text=(
            "ID of the project that receives flags from this project. It must be in the same organization, "
            "must not send flags, and must not receive flags from another project."
        )
    )


class FeatureFlagReplicationLinkViewSet(TeamAndOrgViewSetMixin, viewsets.GenericViewSet):
    """Links that let this project send feature flags to other projects, or receive them from one."""

    scope_object = "project"
    serializer_class = FeatureFlagReplicationLinkSerializer
    pagination_class = None

    def _can_admin(self, request: Request, project_id: int) -> bool:
        # The URL scopes the credential to this project only, so the other project of a link needs its own check.
        return credential_admits_team(request, project_id, self.team.organization_id) and authorization.check(
            resource=Resource.project(project_id), action=Action.EDIT, subject=request_subject(request)
        )

    def _can_view(self, request: Request, project_id: int) -> bool:
        return project_id == self.team.pk or can_view_linked_project(request, project_id, self.team.organization_id)

    def _visible_link_data(self, request: Request, link: ReplicationLink) -> dict[str, Any]:
        data = dict(FeatureFlagReplicationLinkSerializer(link).data)
        for field in ("source_project", "target_project"):
            if not self._can_view(request, data[field]["id"]):
                data[field] = None
        return data

    @validated_request(
        responses={200: OpenApiResponse(response=FeatureFlagReplicationLinkSerializer(many=True))},
        summary="List replication links",
        description="List the links where this project sends feature flags or receives them.",
    )
    def list(self, request: Request, *args, **kwargs) -> Response:
        return Response([self._visible_link_data(request, link) for link in links_of_project(self.team.pk)])

    @validated_request(
        request_serializer=CreateFeatureFlagReplicationLinkSerializer,
        responses={201: OpenApiResponse(response=FeatureFlagReplicationLinkSerializer)},
        summary="Link a project to receive flags",
        description=(
            "Let this project send feature flags to another project of the organization. "
            "Flags replicate only after each flag opts in. Requires admin access to both projects."
        ),
    )
    def create(self, request: Request, *args, **kwargs) -> Response:
        user = cast(User, request.user)
        if not replication_enabled(user, str(self.team.organization_id)):
            raise PermissionDenied(REPLICATION_UNAVAILABLE_ERROR)
        if not self._can_admin(request, self.team.pk):
            raise PermissionDenied(ADMIN_OF_BOTH_PROJECTS_ERROR)
        target = Team.objects.filter(
            pk=request.validated_data["target_project_id"], organization_id=self.team.organization_id
        ).first()
        # A project the caller can't see gets the same answer as a missing one, so IDs can't be probed.
        if target is None or not self._can_view(request, target.pk):
            raise NotFound(PROJECT_NOT_FOUND_ERROR)
        if not self._can_admin(request, target.pk):
            raise PermissionDenied(ADMIN_OF_BOTH_PROJECTS_ERROR)
        link = create_replication_link(self.team, target, user=user, was_impersonated=is_impersonated(request))
        return Response(FeatureFlagReplicationLinkSerializer(link).data, status=status.HTTP_201_CREATED)

    @validated_request(
        responses={204: None},
        summary="Remove a replication link",
        description=(
            "Stop sending feature flags between the two projects. Requires admin access to this project, "
            "so either project can stop the replication."
        ),
    )
    def destroy(self, request: Request, *args, **kwargs) -> Response:
        if not self._can_admin(request, self.team.pk):
            raise PermissionDenied(ADMIN_TO_UNLINK_ERROR)
        try:
            link_id = int(kwargs["pk"])
        except ValueError:
            raise NotFound(LINK_NOT_FOUND_ERROR)
        if not delete_replication_link(
            self.team.pk, link_id, user=cast(User, request.user), was_impersonated=is_impersonated(request)
        ):
            raise NotFound(LINK_NOT_FOUND_ERROR)
        return Response(status=status.HTTP_204_NO_CONTENT)
