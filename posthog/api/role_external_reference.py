from typing import Any

from django.db import IntegrityError, transaction
from django.db.models import Q, QuerySet

from drf_spectacular.utils import extend_schema, extend_schema_view
from rest_framework import mixins, serializers, viewsets
from rest_framework.decorators import action
from rest_framework.request import Request
from rest_framework.response import Response

from posthog.api.fields import OrganizationAdminCharField
from posthog.api.routing import TeamAndOrgViewSetMixin
from posthog.api.scoped_related_fields import OrgScopedPrimaryKeyRelatedField
from posthog.api.shared import UserBasicSerializer
from posthog.models.utils import strict_fetch
from posthog.permissions import OrganizationAdminWritePermissions, TimeSensitiveActionPermission

from products.access_control.backend.facade import api as access_control_api
from products.access_control.backend.facade.contracts import RoleSyncMode
from products.access_control.backend.models.role import Role
from products.access_control.backend.models.role_external_reference import RoleExternalReference


class OrganizationRoleScopedPrimaryKeyRelatedField(OrgScopedPrimaryKeyRelatedField):
    scope_field = "organization"


def _prepare_reference_edit(instance: RoleExternalReference, *, detach_source: bool) -> None:
    try:
        access_control_api.prepare_external_role_reference_edit(
            organization_id=instance.organization_id,
            reference_id=instance.id,
            updated_at=instance.updated_at,
            detach_source=detach_source,
        )
    except access_control_api.ExternalRoleSyncConflictError as error:
        raise serializers.ValidationError(str(error)) from error


class RoleExternalReferenceSerializer(serializers.ModelSerializer):
    created_by = UserBasicSerializer(read_only=True, allow_null=True)
    role = OrganizationRoleScopedPrimaryKeyRelatedField(
        queryset=Role.objects.all(),
        help_text="PostHog role UUID this external role maps to.",
    )

    match_reason = OrganizationAdminCharField(
        read_only=True, allow_null=True, help_text="Matching evidence for organization admins and owners."
    )

    class Meta:
        model = RoleExternalReference
        fields = [
            "id",
            "provider",
            "provider_organization_id",
            "provider_role_id",
            "provider_role_slug",
            "provider_role_name",
            "role",
            "sync_mode",
            "match_reason",
            "orphaned_at",
            "last_synced_at",
            "created_at",
            "updated_at",
            "created_by",
        ]
        read_only_fields = [
            "id",
            "sync_mode",
            "match_reason",
            "orphaned_at",
            "last_synced_at",
            "created_at",
            "updated_at",
            "created_by",
        ]
        extra_kwargs = {
            "provider": {"help_text": "Integration kind (e.g., github, linear, jira, slack)."},
            "provider_organization_id": {"help_text": "Provider organization/workspace/site identifier."},
            "provider_role_id": {"help_text": "Stable provider role identifier."},
            "provider_role_slug": {"help_text": "Human-friendly provider role identifier."},
            "provider_role_name": {"help_text": "Display name of the provider role."},
            "sync_mode": {
                "help_text": "How membership updates from the external team apply (`manual`, `proposed`, or `auto`)."
            },
            "orphaned_at": {
                "help_text": "Timestamp when the external team disappeared on the provider while keeping the PostHog role."
            },
            "last_synced_at": {"help_text": "Timestamp of the most recent external team sync."},
        }

    def update(self, instance: RoleExternalReference, validated_data: dict[str, Any]) -> RoleExternalReference:
        binding_changed = any(
            key in validated_data and validated_data[key] != getattr(instance, key)
            for key in ("role", "provider", "provider_organization_id", "provider_role_id")
        )
        _prepare_reference_edit(instance, detach_source=binding_changed)
        if binding_changed:
            validated_data.update(
                sync_mode=RoleSyncMode.MANUAL, match_reason=None, last_synced_at=None, orphaned_at=None
            )
        for field, value in validated_data.items():
            setattr(instance, field, value)
        instance.save(update_fields=[*validated_data, "updated_at"])
        return instance

    def create(self, validated_data: dict[str, Any]) -> RoleExternalReference:
        validated_data["organization"] = self.context["view"].organization
        validated_data["created_by"] = self.context["request"].user
        return super().create(validated_data)

    def save(self, **kwargs: Any) -> RoleExternalReference:
        try:
            with transaction.atomic():
                return super().save(**kwargs)
        except IntegrityError as error:
            field = access_control_api.external_role_reference_conflict_field(error)
            if field is None:
                raise
            raise serializers.ValidationError(
                {
                    "non_field_errors": [
                        f"A role external reference with this provider, organization, and role {field} already exists."
                    ]
                }
            ) from error


class RoleLookupQuerySerializer(serializers.Serializer):
    provider = serializers.CharField(help_text="Integration kind (e.g., github, linear, jira, slack).")
    provider_organization_id = serializers.CharField(help_text="Provider organization/workspace/site identifier.")
    provider_role_slug = serializers.CharField(required=False, help_text="Human-friendly provider role identifier.")
    provider_role_id = serializers.CharField(required=False, help_text="Stable provider role identifier.")

    def validate(self, data: dict[str, Any]) -> dict[str, Any]:
        if not data.get("provider_role_slug") and not data.get("provider_role_id"):
            raise serializers.ValidationError("Either provider_role_slug or provider_role_id must be provided.")
        return data


class RoleLookupResponseSerializer(serializers.Serializer):
    reference = RoleExternalReferenceSerializer(
        allow_null=True, help_text="Matching reference, or null if none exists."
    )


class RoleExternalReferenceListQuerySerializer(serializers.Serializer):
    provider = serializers.CharField(
        required=False,
        help_text="Filter references by integration kind (e.g., github, linear, jira, slack).",
    )
    provider_organization_id = serializers.CharField(
        required=False,
        help_text="Filter references by provider organization/workspace/site identifier.",
    )
    role_id = serializers.UUIDField(
        required=False,
        help_text="Filter references mapped to a specific PostHog role UUID.",
    )


@extend_schema(extensions={"x-product": "integrations"})
@extend_schema_view(list=extend_schema(parameters=[RoleExternalReferenceListQuerySerializer]))
class RoleExternalReferenceViewSet(
    TeamAndOrgViewSetMixin,
    mixins.ListModelMixin,
    mixins.CreateModelMixin,
    mixins.UpdateModelMixin,
    mixins.DestroyModelMixin,
    viewsets.GenericViewSet,
):
    scope_object = "organization"
    serializer_class = RoleExternalReferenceSerializer
    queryset = RoleExternalReference.objects.select_related("created_by", "role").all()
    permission_classes = [OrganizationAdminWritePermissions, TimeSensitiveActionPermission]

    @transaction.atomic
    def perform_destroy(self, instance: RoleExternalReference) -> None:
        _prepare_reference_edit(instance, detach_source=True)
        super().perform_destroy(instance)

    def safely_get_queryset(self, queryset: QuerySet) -> QuerySet:
        if self.action == "list":
            queryset = strict_fetch(queryset)

        provider = self.request.query_params.get("provider")
        if provider:
            queryset = queryset.filter(provider=provider)

        provider_organization_id = self.request.query_params.get("provider_organization_id")
        if provider_organization_id:
            queryset = queryset.filter(provider_organization_id__iexact=provider_organization_id)

        role_id = self.request.query_params.get("role_id")
        if role_id:
            queryset = queryset.filter(role_id=role_id)

        return queryset.order_by("provider", "provider_organization_id", "provider_role_slug", "provider_role_name")

    @extend_schema(parameters=[RoleLookupQuerySerializer], responses={200: RoleLookupResponseSerializer})
    @action(detail=False, methods=["GET"], url_path="lookup")
    def lookup(self, request: Request, **kwargs: Any) -> Response:
        query = RoleLookupQuerySerializer(data=request.query_params)
        query.is_valid(raise_exception=True)

        base_q = Q(
            organization=self.organization,
            provider=query.validated_data["provider"],
            provider_organization_id__iexact=query.validated_data["provider_organization_id"],
        )

        match_q = Q()
        if query.validated_data.get("provider_role_slug"):
            match_q |= Q(provider_role_slug__iexact=query.validated_data["provider_role_slug"])
        if query.validated_data.get("provider_role_id"):
            match_q |= Q(provider_role_id__iexact=query.validated_data["provider_role_id"])

        reference = (
            self.queryset.filter(base_q & match_q, orphaned_at__isnull=True)
            .exclude(sync_mode=RoleSyncMode.PROPOSED)
            .first()
        )

        serializer = self.get_serializer(reference) if reference else None
        return Response({"reference": serializer.data if serializer else None})
