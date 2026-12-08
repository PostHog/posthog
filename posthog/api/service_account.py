from datetime import datetime
from typing import Any, cast
from uuid import UUID

from django.db import transaction
from django.db.models import QuerySet
from django.shortcuts import get_object_or_404

from drf_spectacular.utils import extend_schema
from loginas.utils import is_impersonated_session
from rest_framework import mixins, serializers, status, viewsets
from rest_framework.exceptions import PermissionDenied
from rest_framework.request import Request
from rest_framework.response import Response

from posthog.api.mixins import ValidatedRequest, validated_request
from posthog.api.personal_api_key import (
    PersonalAPIKeyRollSerializer,
    PersonalAPIKeySerializer,
    normalize_personal_api_key_scopes,
    validate_expiry_change,
    validate_future_expiry,
)
from posthog.api.routing import TeamAndOrgViewSetMixin
from posthog.api.shared import UserBasicSerializer
from posthog.api.utils import action
from posthog.auth import SessionAuthentication
from posthog.helpers.two_factor_session import enforce_credential_two_factor
from posthog.ip_restrictions import enforce_credential_ip_restrictions
from posthog.models import OrganizationMembership, PersonalAPIKey, User
from posthog.models.activity_logging.activity_log import Detail, log_activity
from posthog.models.activity_logging.signal_handlers import organization_membership_context
from posthog.models.utils import strict_fetch
from posthog.permissions import OrganizationAdminReadPermissions, TimeSensitiveActionPermission
from posthog.service_accounts import operations
from posthog.utils import posthoganalytics


class ServiceAccountSerializer(serializers.ModelSerializer):
    id = serializers.UUIDField(
        source="user.uuid", read_only=True, help_text="Stable identifier of the service account."
    )
    name = serializers.CharField(
        source="user.first_name", read_only=True, help_text="Display name of the service account."
    )
    user = UserBasicSerializer(read_only=True, help_text="User identity used for permissions and object attribution.")
    is_active = serializers.BooleanField(
        source="user.is_active", read_only=True, help_text="Whether credentials can authenticate as this account."
    )
    created_at = serializers.DateTimeField(
        source="user.date_joined", read_only=True, help_text="When the service account was created."
    )

    deleted_at = serializers.DateTimeField(
        source="user.service_account_state.deleted_at",
        read_only=True,
        default=None,
        allow_null=True,
        help_text="When the account was soft-deleted, or null if it has not been deleted.",
    )

    class Meta:
        model = OrganizationMembership
        fields = ["id", "name", "user", "is_active", "created_at", "deleted_at"]


class ServiceAccountActionSerializer(serializers.Serializer):
    def validate(self, attrs: dict[str, Any]) -> dict[str, Any]:
        unknown_fields = set(self.initial_data) - self.fields.keys()
        if unknown_fields:
            raise serializers.ValidationError(dict.fromkeys(unknown_fields, "This field cannot be set."))
        return attrs


class ServiceAccountWriteSerializer(ServiceAccountActionSerializer):
    name = serializers.CharField(max_length=150, help_text="Display name of the service account.")


class ServiceAccountListSerializer(serializers.Serializer):
    include_deleted = serializers.BooleanField(default=False, help_text="Include soft-deleted accounts.")


class ServiceAccountAPIKeySerializer(serializers.ModelSerializer):
    id = serializers.CharField(read_only=True, help_text="Identifier of the API key.")
    mask_value = serializers.CharField(
        read_only=True, allow_null=True, help_text="Masked hint identifying the key, never its secret."
    )
    scopes = serializers.ListField(
        child=serializers.CharField(), read_only=True, help_text="API scopes granted to the key."
    )
    scoped_teams = serializers.ListField(
        child=serializers.IntegerField(),
        read_only=True,
        allow_null=True,
        help_text="Project IDs the key is restricted to. Empty or null means no project restriction.",
    )
    scoped_organizations = serializers.ListField(
        child=serializers.CharField(),
        read_only=True,
        allow_null=True,
        help_text="Organization IDs the key is restricted to. Empty or null means no organization restriction.",
    )
    created_at = serializers.DateTimeField(read_only=True, help_text="When the key was created.")
    last_used_at = serializers.DateTimeField(
        read_only=True, allow_null=True, help_text="When the key last authenticated a request."
    )
    expires_at = serializers.DateTimeField(
        read_only=True, allow_null=True, help_text="When the key expires. Null means it never expires."
    )

    description = serializers.CharField(read_only=True, allow_null=True, help_text="What the key is used for.")
    last_rolled_at = serializers.DateTimeField(
        read_only=True, allow_null=True, help_text="When the key was last rotated."
    )

    class Meta:
        model = PersonalAPIKey
        extra_kwargs = {"label": {"read_only": True, "help_text": "Name given to the API key."}}
        fields = [
            "id",
            "label",
            "mask_value",
            "description",
            "last_rolled_at",
            "scopes",
            "scoped_teams",
            "scoped_organizations",
            "created_at",
            "last_used_at",
            "expires_at",
        ]


class ServiceAccountAPIKeyWriteSerializer(serializers.Serializer):
    label = serializers.CharField(max_length=40, required=False, help_text="Name given to the API key.")  # type: ignore[assignment]
    description = serializers.CharField(
        max_length=1000, required=False, allow_blank=True, allow_null=True, help_text="What the key is used for."
    )
    scopes = serializers.ListField(
        child=serializers.CharField(),
        allow_empty=False,
        required=False,
        help_text="API scopes granted to the key. Use '*' for all scopes.",
    )
    scoped_teams = serializers.ListField(
        child=serializers.IntegerField(),
        required=False,
        help_text="Project IDs to restrict the key to within this organization. Empty means all projects the account can access.",
    )
    expires_at = serializers.DateTimeField(
        required=False,
        allow_null=True,
        help_text="When the key stops working. Null means the key never expires.",
    )

    def validate_description(self, description: str | None) -> str | None:
        return description or None

    def validate(self, attrs: dict[str, Any]) -> dict[str, Any]:
        unknown_fields = set(self.initial_data) - self.fields.keys()
        if unknown_fields:
            raise serializers.ValidationError(dict.fromkeys(unknown_fields, "This field cannot be set."))
        return attrs


class ServiceAccountAPIKeyCreateSerializer(ServiceAccountAPIKeyWriteSerializer):
    label = serializers.CharField(max_length=40, help_text="Name given to the API key.")
    scopes = serializers.ListField(
        child=serializers.CharField(),
        allow_empty=False,
        help_text="API scopes granted to the key. Use '*' for all scopes.",
    )

    def validate_expires_at(self, expires_at: datetime | None) -> datetime | None:
        return validate_future_expiry(expires_at)


class ServiceAccountAPIKeyCreatedSerializer(ServiceAccountAPIKeySerializer):
    value = serializers.CharField(
        read_only=True, help_text="Secret key value, returned only when the key is created or rolled."
    )

    class Meta(ServiceAccountAPIKeySerializer.Meta):
        fields = [*ServiceAccountAPIKeySerializer.Meta.fields, "value"]


def _is_deleted(membership: OrganizationMembership) -> bool:
    state = getattr(membership.user, "service_account_state", None)
    return state is not None and state.deleted_at is not None


@extend_schema(extensions={"x-product": "core"})
class ServiceAccountViewSet(
    TeamAndOrgViewSetMixin,
    mixins.ListModelMixin,
    mixins.RetrieveModelMixin,
    viewsets.GenericViewSet,
):
    scope_object = "organization_member"
    scope_object_read_actions = ["list", "retrieve", "api_keys"]
    scope_object_write_actions = [
        "create",
        "partial_update",
        "create_api_key",
        "update_api_key",
        "delete_api_key",
        "roll_api_key",
        "destroy",
    ]
    queryset = OrganizationMembership.objects.none()
    serializer_class = ServiceAccountSerializer
    permission_classes = [OrganizationAdminReadPermissions, TimeSensitiveActionPermission]
    lookup_field = "user__uuid"
    lookup_url_kwarg = "pk"
    path_parameters = {"pk": UUID, "key_id": str}
    http_method_names = ["get", "post", "patch", "delete", "head", "options"]
    time_sensitive_allow_actions = ["partial_update"]

    def safely_get_queryset(self, queryset: QuerySet) -> QuerySet:
        include_deleted = self.action in ("retrieve", "destroy", "restore")
        if self.action == "list":
            include_deleted = self.request.validated_query_data["include_deleted"]
        queryset = operations.service_accounts(self.organization, include_deleted=include_deleted)
        if self.action in {"create_api_key", "update_api_key", "delete_api_key", "roll_api_key"}:
            queryset = queryset.select_for_update(of=("self", "user"), no_key=True)
        return queryset

    @validated_request(
        query_serializer=ServiceAccountListSerializer, responses={200: ServiceAccountSerializer(many=True)}
    )
    def list(self, request: ValidatedRequest, **kwargs: Any) -> Response:
        return super().list(request, **kwargs)

    @extend_schema(operation_id="service_accounts_api_keys_list", responses=ServiceAccountAPIKeySerializer(many=True))
    @action(methods=["GET"], detail=True, pagination_class=None)
    def api_keys(self, request: Request, **kwargs: Any) -> Response:
        membership = self.get_object()
        keys = strict_fetch(operations.api_keys(membership).order_by("-created_at", "id"))
        return Response(ServiceAccountAPIKeySerializer(keys, many=True).data)

    @api_keys.mapping.post
    @validated_request(
        ServiceAccountAPIKeyCreateSerializer,
        responses={201: ServiceAccountAPIKeyCreatedSerializer},
        operation_id="service_accounts_api_keys_create",
    )
    @transaction.atomic
    def create_api_key(self, request: ValidatedRequest, **kwargs: Any) -> Response:
        self.check_key_write_session(request)
        self.check_creation_enabled(request)
        membership = self.get_object()
        data = request.validated_data
        organization_ids = [str(self.organization.id)]
        team_ids = data.get("scoped_teams", [])
        scopes = normalize_personal_api_key_scopes(data["scopes"], membership.user)
        enforce_credential_ip_restrictions(request, organization_ids, team_ids)
        enforce_credential_two_factor(request, organization_ids, team_ids)
        minted = operations.create_api_key(
            membership,
            label=data["label"],
            scopes=scopes,
            team_ids=team_ids,
            expires_at=data.get("expires_at"),
            description=data.get("description"),
        )
        result = {**ServiceAccountAPIKeySerializer(minted.key).data, "value": minted.value}
        return Response(result, status=status.HTTP_201_CREATED)

    @validated_request(
        ServiceAccountAPIKeyWriteSerializer,
        responses={200: ServiceAccountAPIKeySerializer},
        operation_id="service_accounts_api_keys_partial_update",
    )
    @action(methods=["PATCH"], detail=True, url_path=r"api_keys/(?P<key_id>[^/.]+)")
    @transaction.atomic
    def update_api_key(self, request: ValidatedRequest, **kwargs: Any) -> Response:
        self.check_key_write_session(request)
        membership = self.get_object()
        key = self.get_key_for_write(request, membership)
        data = request.validated_data
        if "scopes" in data:
            data["scopes"] = normalize_personal_api_key_scopes(
                data["scopes"], membership.user, existing_scopes=key.scopes or []
            )
        if "expires_at" in data:
            try:
                validate_expiry_change(data["expires_at"], key)
            except serializers.ValidationError as error:
                raise serializers.ValidationError({"expires_at": error.detail}) from None
        if "scoped_teams" in data:
            data["scoped_teams"] = list(operations.api_key_teams(membership, data["scoped_teams"]).team_ids or [])
        data["scoped_organizations"] = [str(self.organization.id)]
        serializer = PersonalAPIKeySerializer(context={"request": request})
        key = serializer.update(key, data)
        return Response(ServiceAccountAPIKeySerializer(key).data)

    @update_api_key.mapping.delete
    @extend_schema(operation_id="service_accounts_api_keys_destroy", responses={204: None})
    @transaction.atomic
    def delete_api_key(self, request: Request, **kwargs: Any) -> Response:
        self.check_key_write_session(request)
        membership = self.get_object()
        key = self.get_key_for_write(request, membership)
        key.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)

    @validated_request(
        PersonalAPIKeyRollSerializer,
        responses={200: ServiceAccountAPIKeyCreatedSerializer},
        operation_id="service_accounts_api_keys_roll",
    )
    @action(methods=["POST"], detail=True, url_path=r"api_keys/(?P<key_id>[^/.]+)/roll")
    @transaction.atomic
    def roll_api_key(self, request: ValidatedRequest, **kwargs: Any) -> Response:
        self.check_key_write_session(request)
        self.check_creation_enabled(request)
        membership = self.get_object()
        if not membership.user.is_active:
            raise serializers.ValidationError("Enable this service account before rolling an API key.")
        key = self.get_key_for_write(request, membership)
        serializer = PersonalAPIKeySerializer()
        key = serializer.roll(key, **request.validated_data)
        return Response({**ServiceAccountAPIKeySerializer(key).data, "value": serializer.get_key_value(key)})

    def check_key_write_session(self, request: Request) -> None:
        if not isinstance(request.successful_authenticator, SessionAuthentication) or is_impersonated_session(request):
            raise PermissionDenied("Sign in with your own account to manage API keys.")

    def get_key_for_write(self, request: Request, membership: OrganizationMembership) -> PersonalAPIKey:
        key = get_object_or_404(operations.api_keys(membership).select_for_update(), pk=self.kwargs["key_id"])
        organization_ids = [str(self.organization.id)]
        enforce_credential_ip_restrictions(request, organization_ids, key.scoped_teams)
        enforce_credential_two_factor(request, organization_ids, key.scoped_teams)
        return key

    def check_creation_enabled(self, request: Request) -> None:
        if not posthoganalytics.feature_enabled(
            "service-accounts",
            str(cast(User, request.user).distinct_id),
            groups={"organization": str(self.organization.id)},
            group_properties={"organization": {"id": str(self.organization.id)}},
            only_evaluate_locally=False,
            send_feature_flag_events=False,
        ):
            raise PermissionDenied("Service account creation is not enabled for this organization.")

    @validated_request(ServiceAccountWriteSerializer, responses={201: ServiceAccountSerializer})
    def create(self, request: ValidatedRequest, **kwargs: Any) -> Response:
        self.check_creation_enabled(request)
        membership = operations.create_service_account(self.organization, name=request.validated_data["name"])
        return Response(self.get_serializer(membership).data, status=status.HTTP_201_CREATED)

    @validated_request(ServiceAccountWriteSerializer, responses={200: ServiceAccountSerializer})
    def partial_update(self, request: ValidatedRequest, **kwargs: Any) -> Response:
        membership = self.get_object()
        membership = operations.rename_service_account(
            self.organization, membership.user.uuid, name=request.validated_data["name"]
        )
        return Response(self.get_serializer(membership).data)

    @extend_schema(responses={204: None})
    def destroy(self, request: ValidatedRequest, **kwargs: Any) -> Response:
        membership = self.get_object()
        already_deleted = _is_deleted(membership)
        operations.delete_service_account(self.organization, membership.user.uuid)
        if not already_deleted:
            self._log_account_activity(membership, "deleted")
        return Response(status=status.HTTP_204_NO_CONTENT)

    @action(methods=["POST"], detail=True, required_scopes=["organization_member:write"])
    @validated_request(ServiceAccountActionSerializer, responses={200: ServiceAccountSerializer})
    def restore(self, request: ValidatedRequest, **kwargs: Any) -> Response:
        membership = self.get_object()
        was_deleted = _is_deleted(membership)
        membership = operations.restore_service_account(self.organization, membership.user.uuid)
        if was_deleted:
            self._log_account_activity(membership, "restored")
        return Response(self.get_serializer(membership).data)

    def _log_account_activity(self, membership: OrganizationMembership, activity: str) -> None:
        # These changes live on the account's user row, which the membership activity log does not watch, so the
        # action records them under the membership with the same context.
        log_activity(
            organization_id=membership.organization_id,
            team_id=None,
            user=cast(User, self.request.user),
            was_impersonated=is_impersonated_session(self.request),
            item_id=membership.id,
            scope="OrganizationMembership",
            activity=activity,
            detail=Detail(name=membership.user.first_name, context=organization_membership_context(membership)),
        )
