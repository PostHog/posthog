from __future__ import annotations

import dataclasses
from typing import cast
from uuid import UUID

from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiParameter, OpenApiResponse, extend_schema, extend_schema_serializer
from rest_framework import serializers, status, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import NotFound, PermissionDenied
from rest_framework.permissions import IsAuthenticated
from rest_framework.request import Request
from rest_framework.response import Response

from posthog.api.routing import TeamAndOrgViewSetMixin
from posthog.auth import OAuthAccessTokenAuthentication, PersonalAPIKeyAuthentication, SessionAuthentication
from posthog.models.user import User
from posthog.permissions import APIScopePermission

from products.signals.backend.facade.github_identity import (
    ExternalRoleReferenceNotFoundError,
    ExternalRoleSyncUnavailableError,
    GitHubMemberMappingNotFoundError,
    GitHubMemberMappingRecord,
    GitHubMemberMappingStatus,
    InvalidGitHubMemberMappingError,
    RoleSyncActionMode,
    VerifiedGitHubMemberMappingError,
    apply_role_external_reference_sync,
    confirm_github_member_mapping,
    delete_member_mapping,
    get_pending_member_mapping_for_user,
    is_organization_github_identity_sync_in_progress,
    list_github_member_mappings,
    reject_github_member_mapping,
    request_on_demand_organization_github_identity_sync,
    upsert_manual_github_member_mapping,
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
    confidence = serializers.FloatField(
        read_only=True,
        help_text="Confidence score between 0.0 and 1.0.",
    )
    reason = serializers.CharField(
        read_only=True,
        help_text="Human-readable explanation for how this mapping was established or proposed.",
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
    mappings = GitHubMemberMappingSerializer(
        many=True,
        read_only=True,
        help_text="GitHub member mappings in this organization (`verified`, `confirmed`, and `proposed`).",
    )
    sync_in_progress = serializers.BooleanField(
        read_only=True,
        default=False,
        help_text="True while a background GitHub identity and role sync is running for this organization.",
    )


class GitHubMemberMappingPendingSelfResponseSerializer(serializers.Serializer):
    mapping = GitHubMemberMappingSerializer(
        allow_null=True,
        read_only=True,
        help_text="Pending proposed GitHub mapping for the current user, or null when none awaits confirmation.",
    )


class GitHubMemberMappingUpsertSerializer(serializers.Serializer):
    github_login = serializers.CharField(
        max_length=255,
        help_text="GitHub username to link (with or without leading `@`).",
    )
    organization_member_id = serializers.UUIDField(
        help_text="PostHog organization membership UUID to link to this GitHub username.",
    )


class GitHubIdentitySyncResponseSerializer(serializers.Serializer):
    verified_members = serializers.IntegerField(
        read_only=True,
        help_text="Members verified directly from GitHub OAuth connections.",
    )
    proposed_members = serializers.IntegerField(
        read_only=True,
        help_text="Unlinked GitHub handles matched as new member proposals.",
    )
    created_roles = serializers.IntegerField(
        read_only=True,
        help_text="New PostHog roles created from GitHub teams.",
    )
    updated_roles = serializers.IntegerField(
        read_only=True,
        help_text="Existing GitHub role references refreshed.",
    )
    proposed_roles = serializers.IntegerField(
        read_only=True,
        help_text="Pre-existing PostHog roles matched as sync proposals without mutating members.",
    )
    orphaned_references = serializers.IntegerField(
        read_only=True,
        help_text="Previously synced references marked orphaned because their GitHub team was deleted.",
    )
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
    mode = serializers.ChoiceField(
        choices=RoleSyncActionMode.choices,
        help_text="Sync operation to apply: `once` (sync members now), `auto` (keep in sync), or `manual` (pause automatic sync).",
    )


class AppliedRoleSyncResponseSerializer(serializers.Serializer):
    id = serializers.UUIDField(read_only=True, help_text="UUID of the external role reference.")
    provider = serializers.CharField(read_only=True, help_text="Integration provider kind (`github`).")
    provider_organization_id = serializers.CharField(read_only=True, help_text="GitHub organization login.")
    provider_role_id = serializers.CharField(read_only=True, help_text="GitHub team ID.")
    provider_role_slug = serializers.CharField(
        allow_null=True, read_only=True, help_text="GitHub team slug, or null when cleared."
    )
    provider_role_name = serializers.CharField(read_only=True, help_text="Display name of the GitHub team.")
    role_id = serializers.UUIDField(read_only=True, help_text="Linked PostHog role UUID.")
    role_name = serializers.CharField(read_only=True, help_text="Display name of the linked PostHog role.")
    sync_mode = serializers.CharField(read_only=True, help_text="Updated sync mode (`manual`, `proposed`, or `auto`).")
    role_created_by_sync = serializers.BooleanField(
        read_only=True, help_text="Whether the linked PostHog role was created by GitHub sync."
    )
    match_reason = serializers.CharField(
        allow_null=True, read_only=True, help_text="Explanation recorded for a proposed match, if any."
    )
    orphaned_at = serializers.DateTimeField(
        allow_null=True, read_only=True, help_text="Timestamp when the GitHub team disappeared, or null."
    )
    last_synced_at = serializers.DateTimeField(
        allow_null=True, read_only=True, help_text="Timestamp of the most recent roster sync."
    )


def _serialize_mapping(record: GitHubMemberMappingRecord) -> dict[str, object]:
    return GitHubMemberMappingSerializer(dataclasses.asdict(record)).data


def _parse_uuid_pk(raw: object) -> UUID:
    try:
        return UUID(str(raw))
    except (TypeError, ValueError) as exc:
        raise NotFound() from exc


class SignalGitHubIdentityViewSet(TeamAndOrgViewSetMixin, viewsets.GenericViewSet):
    serializer_class = GitHubMemberMappingSerializer
    authentication_classes = [SessionAuthentication, PersonalAPIKeyAuthentication, OAuthAccessTokenAuthentication]
    permission_classes = [IsAuthenticated, APIScopePermission, ScoutCanonicalTeamAccessPermission]
    scope_object = "inbox"
    requires_resource_level_access = True
    pagination_class = None

    def _canonical_organization_id(self) -> UUID:
        canonical_team = self.team.parent_team or self.team
        return canonical_team.organization_id

    def _require_org_admin(self, request: Request) -> UUID:
        org_id = self._canonical_organization_id()
        user = cast(User, request.user)
        if not user_can_manage_organization_github_identity(organization_id=org_id, user=user):
            raise PermissionDenied("Only organization admins can manage GitHub identity and role sync.")
        return org_id

    @extend_schema(
        summary="List GitHub member mappings for the organization",
        description="Return verified, confirmed, and proposed GitHub handle to PostHog member mappings.",
        responses={200: GitHubMemberMappingListResponseSerializer},
        operation_id="signals_github_identity_list",
    )
    def list(self, request: Request, *args: object, **kwargs: object) -> Response:
        org_id = self._canonical_organization_id()
        records = list_github_member_mappings(organization_id=org_id, include_unmatched=False)
        payload = {
            "mappings": [dataclasses.asdict(record) for record in records],
            "sync_in_progress": is_organization_github_identity_sync_in_progress(org_id),
        }
        return Response(GitHubMemberMappingListResponseSerializer(payload).data)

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
            record = upsert_manual_github_member_mapping(
                organization_id=org_id,
                github_login=serializer.validated_data["github_login"],
                organization_member_id=serializer.validated_data["organization_member_id"],
                actor_user=cast(User, request.user),
            )
        except (InvalidGitHubMemberMappingError, VerifiedGitHubMemberMappingError) as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        return Response(_serialize_mapping(record), status=status.HTTP_200_OK)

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
            delete_member_mapping(organization_id=org_id, mapping_id=mapping_id)
        except GitHubMemberMappingNotFoundError as exc:
            raise NotFound() from exc
        except VerifiedGitHubMemberMappingError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        return Response(status=status.HTTP_204_NO_CONTENT)

    @extend_schema(
        summary="Get pending proposed GitHub mapping for the current user",
        description="Return the highest-confidence proposed GitHub handle awaiting confirmation by the signed-in user.",
        responses={200: GitHubMemberMappingPendingSelfResponseSerializer},
        operation_id="signals_github_identity_pending_self_retrieve",
    )
    @action(detail=False, methods=["GET"], url_path="pending_self")
    def pending_self(self, request: Request, *args: object, **kwargs: object) -> Response:
        org_id = self._canonical_organization_id()
        pending = get_pending_member_mapping_for_user(organization_id=org_id, user=cast(User, request.user))
        return Response(
            GitHubMemberMappingPendingSelfResponseSerializer(
                {"mapping": dataclasses.asdict(pending) if pending is not None else None}
            ).data
        )

    @extend_schema(
        summary="Confirm a proposed GitHub member mapping",
        description="Confirm a proposed GitHub handle mapping. Members may confirm their own proposal; admins may confirm any.",
        request=None,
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
            404: OpenApiResponse(response=GitHubIdentityErrorSerializer),
        },
        operation_id="signals_github_identity_confirm_create",
    )
    @action(detail=True, methods=["POST"], url_path="confirm")
    def confirm(self, request: Request, pk: str | None = None, *args: object, **kwargs: object) -> Response:
        org_id = self._canonical_organization_id()
        user = cast(User, request.user)
        is_admin = user_can_manage_organization_github_identity(organization_id=org_id, user=user)
        mapping_id = _parse_uuid_pk(pk)
        try:
            record = confirm_github_member_mapping(
                organization_id=org_id,
                mapping_id=mapping_id,
                actor_user=user,
                require_self=not is_admin,
            )
        except GitHubMemberMappingNotFoundError as exc:
            raise NotFound() from exc
        return Response(_serialize_mapping(record))

    @extend_schema(
        summary="Reject a proposed GitHub member mapping",
        description="Reject a proposed GitHub handle mapping and record a negative constraint so it is not re-proposed.",
        request=None,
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
        org_id = self._canonical_organization_id()
        user = cast(User, request.user)
        is_admin = user_can_manage_organization_github_identity(organization_id=org_id, user=user)
        mapping_id = _parse_uuid_pk(pk)
        try:
            record = reject_github_member_mapping(
                organization_id=org_id,
                mapping_id=mapping_id,
                actor_user=user,
                require_self=not is_admin,
            )
        except GitHubMemberMappingNotFoundError as exc:
            raise NotFound() from exc
        except VerifiedGitHubMemberMappingError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        return Response(_serialize_mapping(record))

    @extend_schema(
        summary="Sync GitHub teams and member mappings for the organization",
        description="Sync GitHub OAuth identities, propose member and role mappings for unmapped handles/teams, and reconcile auto-synced roles.",
        request=None,
        responses={
            200: GitHubIdentitySyncResponseSerializer,
            403: OpenApiResponse(response=GitHubIdentityErrorSerializer),
        },
        operation_id="signals_github_identity_sync_create",
    )
    @action(detail=False, methods=["POST"], url_path="sync")
    def sync(self, request: Request, *args: object, **kwargs: object) -> Response:
        org_id = self._require_org_admin(request)
        outcome = request_on_demand_organization_github_identity_sync(organization_id=org_id)
        return Response(GitHubIdentitySyncResponseSerializer(dataclasses.asdict(outcome)).data)

    @extend_schema(
        summary="Apply sync mode to a GitHub role reference",
        description="Sync role members once (`once`), keep the role in sync (`auto`), or pause automatic sync (`manual`).",
        request=ApplyRoleSyncRequestSerializer,
        responses={
            200: AppliedRoleSyncResponseSerializer,
            400: OpenApiResponse(response=GitHubIdentityErrorSerializer),
            403: OpenApiResponse(response=GitHubIdentityErrorSerializer),
            404: OpenApiResponse(response=GitHubIdentityErrorSerializer),
        },
        operation_id="signals_github_identity_apply_role_sync_create",
    )
    @action(detail=False, methods=["POST"], url_path="apply_role_sync")
    def apply_role_sync(self, request: Request, *args: object, **kwargs: object) -> Response:
        org_id = self._require_org_admin(request)
        serializer = ApplyRoleSyncRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            updated = apply_role_external_reference_sync(
                organization_id=org_id,
                reference_id=serializer.validated_data["reference_id"],
                mode=RoleSyncActionMode(serializer.validated_data["mode"]),
            )
        except ExternalRoleReferenceNotFoundError as exc:
            raise NotFound() from exc
        except ExternalRoleSyncUnavailableError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        payload = {**dataclasses.asdict(updated), "sync_mode": updated.sync_mode.value}
        return Response(AppliedRoleSyncResponseSerializer(payload).data)
