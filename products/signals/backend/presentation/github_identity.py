from __future__ import annotations

from typing import cast
from uuid import UUID

from django.db import transaction

from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiParameter, OpenApiResponse, extend_schema, extend_schema_serializer
from rest_framework import serializers, status, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import NotFound, PermissionDenied, Throttled
from rest_framework.permissions import SAFE_METHODS, IsAuthenticated
from rest_framework.request import Request
from rest_framework.response import Response

from posthog.api.fields import OrganizationAdminCharField
from posthog.api.pagination import FacadeLimitOffsetPagination
from posthog.api.routing import TeamAndOrgViewSetMixin
from posthog.auth import OAuthAccessTokenAuthentication, PersonalAPIKeyAuthentication, SessionAuthentication
from posthog.egress.github.transport import GitHubRateLimitError
from posthog.egress.transport.transport import EgressBudgetExhausted
from posthog.models.user import User
from posthog.permissions import APIScopePermission, TimeSensitiveActionPermission, get_authenticator_scoped_team_ids

from products.access_control.backend.facade.api import ExternalRoleReferenceNotFoundError, ExternalRoleSyncConflictError
from products.access_control.backend.facade.subject_access_control import restricted_visible_membership_ids
from products.signals.backend.facade.github_identity import (
    GitHubIdentitySyncStatus,
    GitHubMemberMappingNotFoundError,
    GitHubMemberMappingStatus,
    InvalidGitHubMemberMappingError,
    RoleSyncActionMode,
    VerifiedGitHubMemberMappingError,
    delete_member_mapping,
    list_github_member_mappings,
    review_member_mapping,
    upsert_manual_member_mapping,
    user_can_manage_organization_github_identity,
)
from products.signals.backend.presentation.scout_permissions import ScoutCanonicalTeamAccessPermission


class GitHubIdentityErrorSerializer(serializers.Serializer):
    detail = serializers.CharField(help_text="Why the request failed.")


class GitHubMemberMappingSerializer(serializers.Serializer):
    id = serializers.UUIDField(read_only=True, help_text="UUID of the GitHub member mapping row.")
    organization_member_id = serializers.UUIDField(
        allow_null=True,
        read_only=True,
        help_text="PostHog organization membership UUID matched to this GitHub handle, or null when unmatched.",
    )
    user_id = serializers.IntegerField(
        allow_null=True,
        read_only=True,
        help_text="PostHog user integer ID for the matched member, or null when unmatched.",
    )
    user_uuid = serializers.UUIDField(
        allow_null=True,
        read_only=True,
        help_text="PostHog user UUID for the matched member, or null when unmatched.",
    )
    user_email = serializers.EmailField(
        allow_null=True,
        read_only=True,
        help_text="Email address of the matched PostHog member, or null when unmatched.",
    )
    user_first_name = serializers.CharField(
        allow_null=True,
        read_only=True,
        help_text="First name of the matched PostHog member, or null when unmatched.",
    )
    user_last_name = serializers.CharField(
        allow_null=True,
        read_only=True,
        help_text="Last name of the matched PostHog member, or null when unmatched.",
    )
    github_login = serializers.CharField(
        read_only=True,
        help_text="Normalized lowercased GitHub login (without leading `@`).",
    )
    github_user_id = serializers.IntegerField(
        allow_null=True,
        read_only=True,
        help_text="Numeric GitHub account ID when known.",
    )
    status = serializers.ChoiceField(
        choices=GitHubMemberMappingStatus.choices,
        read_only=True,
        help_text="Verification state: `verified`, `confirmed`, `proposed`, or `unmatched`.",
    )
    role_sync_approved = serializers.BooleanField(
        read_only=True, help_text="Whether GitHub OAuth or an organization admin verified this mapping for role sync."
    )
    confidence = serializers.FloatField(
        read_only=True,
        help_text="Confidence score between 0.0 and 1.0.",
    )
    reason = OrganizationAdminCharField(
        read_only=True, help_text="Matching evidence for organization admins and owners."
    )
    last_evaluated_at = serializers.DateTimeField(
        allow_null=True,
        read_only=True,
        help_text="When automated evaluation last checked this GitHub handle.",
    )
    updated_at = serializers.DateTimeField(
        read_only=True,
        help_text="When this mapping record was last modified.",
    )


@extend_schema_serializer(many=False)
class GitHubMemberMappingListResponseSerializer(serializers.Serializer):
    count = serializers.IntegerField(read_only=True, help_text="Total number of visible mappings matching the search.")
    mappings = GitHubMemberMappingSerializer(
        many=True,
        read_only=True,
        help_text="GitHub member mappings in this organization (`verified`, `confirmed`, and `proposed`).",
    )
    sync_status = serializers.ChoiceField(
        choices=GitHubIdentitySyncStatus.choices,
        read_only=True,
        help_text="Status of the latest requested GitHub sync.",
    )
    sync_in_progress = serializers.BooleanField(
        read_only=True,
        default=False,
        help_text="True while a background GitHub identity and role sync is running for this organization.",
    )


class GitHubMemberMappingReviewSerializer(serializers.Serializer):
    organization_member_id = serializers.UUIDField(
        help_text="PostHog organization membership UUID shown in this mapping.",
    )


class GitHubMemberMappingUpsertSerializer(GitHubMemberMappingReviewSerializer):
    github_login = serializers.CharField(
        max_length=255,
        help_text="GitHub username to link (with or without leading `@`).",
    )


class GitHubIdentitySyncResponseSerializer(serializers.Serializer):
    skipped_missing_members_permission = serializers.BooleanField(
        read_only=True,
        help_text="True when at least one GitHub organization installation lacked `members: read` permission.",
    )
    sync_queued = serializers.BooleanField(
        read_only=True,
        default=False,
        help_text="True when an on-demand background sandbox sync was queued for the organization.",
    )


class ApplyRoleSyncRequestSerializer(serializers.Serializer):
    reference_id = serializers.UUIDField(
        help_text="UUID of the `RoleExternalReference` to update.",
    )
    updated_at = serializers.DateTimeField(
        help_text="Last modification time of the external role reference being reviewed."
    )
    mode = serializers.ChoiceField(
        choices=RoleSyncActionMode.choices,
        help_text="Sync operation to apply: `once` (sync members now), `auto` (keep in sync), or `manual` (pause automatic sync).",
    )


def _refresh_memberships_on_commit(organization_id: UUID) -> None:
    from products.signals.backend.facade.github_identity_sync import enqueue_github_identity_sync  # noqa: PLC0415

    transaction.on_commit(
        lambda: enqueue_github_identity_sync(organization_id, allow_sandbox=False, reason="member_mapping_changed"),
        robust=True,
    )


def _parse_uuid_pk(raw: object) -> UUID:
    try:
        return UUID(str(raw))
    except (TypeError, ValueError) as exc:
        raise NotFound() from exc


class GitHubIdentityScopePermission(APIScopePermission):
    def check_team_and_org_permissions(self, request: Request, view: object) -> None:
        super().check_team_and_org_permissions(request, view)
        if get_authenticator_scoped_team_ids(request.successful_authenticator):
            raise PermissionDenied("Use an organization-wide credential to access GitHub mappings.")


class GitHubMemberMappingPagination(FacadeLimitOffsetPagination):
    default_limit = 50
    max_limit = 200


class SignalGitHubIdentityViewSet(TeamAndOrgViewSetMixin, viewsets.GenericViewSet):
    serializer_class = GitHubMemberMappingSerializer
    authentication_classes = [SessionAuthentication, PersonalAPIKeyAuthentication, OAuthAccessTokenAuthentication]
    permission_classes = [
        IsAuthenticated,
        GitHubIdentityScopePermission,
        TimeSensitiveActionPermission,
        ScoutCanonicalTeamAccessPermission,
    ]
    scope_object = "inbox"
    requires_resource_level_access = True
    pagination_class = GitHubMemberMappingPagination

    def dangerously_get_required_scopes(self, request: Request, view: object) -> list[str]:
        if request.method in SAFE_METHODS:
            return ["inbox:read", "organization:read"]
        return ["inbox:write", "organization:write"]

    def _require_org_admin(self, request: Request) -> UUID:
        org_id = self.organization.id
        user = cast(User, request.user)
        if not user_can_manage_organization_github_identity(organization_id=org_id, user=user):
            raise PermissionDenied("Only organization admins can manage GitHub identity and role sync.")
        return org_id

    @extend_schema(
        summary="List GitHub member mappings for the organization",
        description="Return verified, confirmed, and proposed GitHub handle to PostHog member mappings.",
        parameters=[OpenApiParameter("search", str, description="Search by GitHub login, member name, or email.")],
        responses={200: GitHubMemberMappingListResponseSerializer},
        operation_id="signals_github_identity_list",
    )
    def list(self, request: Request, *args: object, **kwargs: object) -> Response:
        from products.signals.backend.facade.github_identity_sync import get_org_sync_status  # noqa: PLC0415

        org_id = self.organization.id
        sync_status = get_org_sync_status(org_id)
        paginator = cast(GitHubMemberMappingPagination, self.paginator)
        page = paginator.read_facade_page(
            request,
            lambda page: list_github_member_mappings(
                organization_id=org_id,
                visible_membership_ids=restricted_visible_membership_ids(self.organization, cast(User, request.user)),
                search=request.query_params.get("search", ""),
                page=page,
            ),
        )
        payload = {
            "count": page.count,
            "mappings": page.results,
            "sync_status": sync_status,
            "sync_in_progress": sync_status == GitHubIdentitySyncStatus.RUNNING,
        }
        return Response(GitHubMemberMappingListResponseSerializer(payload, context=self.get_serializer_context()).data)

    @extend_schema(
        summary="Create or override a GitHub member mapping",
        description="Manually assign a GitHub username to an active PostHog organization member.",
        request=GitHubMemberMappingUpsertSerializer,
        responses={
            200: GitHubMemberMappingSerializer,
            400: OpenApiResponse(response=GitHubIdentityErrorSerializer),
            403: OpenApiResponse(response=GitHubIdentityErrorSerializer),
        },
        operation_id="signals_github_identity_create",
    )
    def create(self, request: Request, *args: object, **kwargs: object) -> Response:
        org_id = self._require_org_admin(request)
        serializer = GitHubMemberMappingUpsertSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            record = upsert_manual_member_mapping(
                organization_id=org_id,
                github_login=serializer.validated_data["github_login"],
                organization_member_id=serializer.validated_data["organization_member_id"],
                actor_user=cast(User, request.user),
            )
        except (InvalidGitHubMemberMappingError, VerifiedGitHubMemberMappingError) as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        _refresh_memberships_on_commit(org_id)
        return Response(self.get_serializer(record).data)

    @extend_schema(
        summary="Delete a non-OAuth GitHub member mapping",
        description="Remove a manual or proposed GitHub member mapping so the handle is unlinked.",
        parameters=[
            OpenApiParameter(
                name="id",
                type=OpenApiTypes.UUID,
                location=OpenApiParameter.PATH,
                description="UUID of the GitHub member mapping row.",
            )
        ],
        responses={
            204: OpenApiResponse(description="Mapping removed."),
            400: OpenApiResponse(response=GitHubIdentityErrorSerializer),
            403: OpenApiResponse(response=GitHubIdentityErrorSerializer),
            404: OpenApiResponse(response=GitHubIdentityErrorSerializer),
        },
        operation_id="signals_github_identity_destroy",
    )
    def destroy(self, request: Request, pk: str | None = None, *args: object, **kwargs: object) -> Response:
        org_id = self._require_org_admin(request)
        mapping_id = _parse_uuid_pk(pk)
        try:
            delete_member_mapping(organization_id=org_id, mapping_id=mapping_id, actor_user=cast(User, request.user))
        except GitHubMemberMappingNotFoundError as exc:
            raise NotFound() from exc
        except VerifiedGitHubMemberMappingError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        _refresh_memberships_on_commit(org_id)
        return Response(status=status.HTTP_204_NO_CONTENT)

    @extend_schema(
        summary="Confirm a proposed GitHub member mapping",
        description="Confirm a proposed GitHub handle mapping. Members may confirm their own proposal; admins may confirm any.",
        request=GitHubMemberMappingReviewSerializer,
        parameters=[
            OpenApiParameter(
                name="id",
                type=OpenApiTypes.UUID,
                location=OpenApiParameter.PATH,
                description="UUID of the GitHub member mapping row.",
            )
        ],
        responses={
            200: GitHubMemberMappingSerializer,
            400: OpenApiResponse(response=GitHubIdentityErrorSerializer),
            404: OpenApiResponse(response=GitHubIdentityErrorSerializer),
        },
        operation_id="signals_github_identity_confirm_create",
    )
    @action(detail=True, methods=["POST"], url_path="confirm")
    def confirm(self, request: Request, pk: str | None = None, *args: object, **kwargs: object) -> Response:
        return self._review_mapping(request, pk, confirm=True)

    @extend_schema(
        summary="Reject a proposed GitHub member mapping",
        description="Reject a proposed GitHub handle mapping and record a negative constraint so it is not re-proposed.",
        request=GitHubMemberMappingReviewSerializer,
        parameters=[
            OpenApiParameter(
                name="id",
                type=OpenApiTypes.UUID,
                location=OpenApiParameter.PATH,
                description="UUID of the GitHub member mapping row.",
            )
        ],
        responses={
            200: GitHubMemberMappingSerializer,
            400: OpenApiResponse(response=GitHubIdentityErrorSerializer),
            404: OpenApiResponse(response=GitHubIdentityErrorSerializer),
        },
        operation_id="signals_github_identity_reject_create",
    )
    @action(detail=True, methods=["POST"], url_path="reject")
    def reject(self, request: Request, pk: str | None = None, *args: object, **kwargs: object) -> Response:
        return self._review_mapping(request, pk, confirm=False)

    def _review_mapping(self, request: Request, pk: str | None, *, confirm: bool) -> Response:
        org_id = self.organization.id
        serializer = GitHubMemberMappingReviewSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            record = review_member_mapping(
                organization_id=org_id,
                mapping_id=_parse_uuid_pk(pk),
                organization_member_id=serializer.validated_data["organization_member_id"],
                actor_user=cast(User, request.user),
                confirm=confirm,
            )
        except GitHubMemberMappingNotFoundError as exc:
            raise NotFound() from exc
        except (InvalidGitHubMemberMappingError, VerifiedGitHubMemberMappingError) as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        if not confirm or record.role_sync_approved:
            _refresh_memberships_on_commit(org_id)
        return Response(self.get_serializer(record).data)

    @extend_schema(
        summary="Sync GitHub teams and member mappings for the organization",
        description="Sync GitHub OAuth identities, propose member and role mappings for unmapped handles/teams, and reconcile auto-synced roles.",
        request=None,
        responses={
            200: GitHubIdentitySyncResponseSerializer,
            403: OpenApiResponse(response=GitHubIdentityErrorSerializer),
            429: OpenApiResponse(response=GitHubIdentityErrorSerializer),
        },
        operation_id="signals_github_identity_sync_create",
    )
    @action(detail=False, methods=["POST"], url_path="sync")
    def sync(self, request: Request, *args: object, **kwargs: object) -> Response:
        from products.signals.backend.facade.github_identity_sync import (
            GitHubIdentitySyncThrottled,
            request_on_demand_organization_github_identity_sync,  # noqa: PLC0415
        )

        org_id = self._require_org_admin(request)
        try:
            outcome = request_on_demand_organization_github_identity_sync(organization_id=org_id)
        except GitHubIdentitySyncThrottled as exc:
            raise Throttled(wait=exc.retry_after) from exc
        return Response(GitHubIdentitySyncResponseSerializer(outcome).data)

    @extend_schema(
        summary="Apply sync mode to a GitHub role reference",
        description="Sync role members once (`once`), keep the role in sync (`auto`), or pause automatic sync (`manual`).",
        request=ApplyRoleSyncRequestSerializer,
        responses={
            204: OpenApiResponse(description="Sync mode applied."),
            400: OpenApiResponse(response=GitHubIdentityErrorSerializer),
            403: OpenApiResponse(response=GitHubIdentityErrorSerializer),
            404: OpenApiResponse(response=GitHubIdentityErrorSerializer),
            409: OpenApiResponse(response=GitHubIdentityErrorSerializer),
            429: OpenApiResponse(response=GitHubIdentityErrorSerializer),
            503: OpenApiResponse(response=GitHubIdentityErrorSerializer),
        },
        operation_id="signals_github_identity_apply_role_sync_create",
    )
    @action(detail=False, methods=["POST"], url_path="apply_role_sync")
    def apply_role_sync(self, request: Request, *args: object, **kwargs: object) -> Response:
        from products.signals.backend.facade.github_identity_sync import (  # noqa: PLC0415
            ExternalRoleSyncUnavailableError,
            apply_role_external_reference_sync,
        )

        org_id = self._require_org_admin(request)
        serializer = ApplyRoleSyncRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            apply_role_external_reference_sync(
                organization_id=org_id,
                reference_id=serializer.validated_data["reference_id"],
                updated_at=serializer.validated_data["updated_at"],
                mode=RoleSyncActionMode(serializer.validated_data["mode"]),
            )
        except ExternalRoleReferenceNotFoundError as exc:
            raise NotFound() from exc
        except ExternalRoleSyncConflictError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_409_CONFLICT)
        except ExternalRoleSyncUnavailableError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        except GitHubRateLimitError as exc:
            from posthog.api.integration import github_rate_limited_response  # noqa: PLC0415

            return github_rate_limited_response(exc)
        except EgressBudgetExhausted:
            return Response(
                {"detail": "GitHub is temporarily unavailable. Try again shortly."},
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )
        return Response(status=status.HTTP_204_NO_CONTENT)
