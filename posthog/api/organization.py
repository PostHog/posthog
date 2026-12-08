from collections.abc import Callable
from functools import cached_property, partial
from typing import Any, Literal, Union, cast
from uuid import UUID

from django.core.validators import URLValidator
from django.db import transaction
from django.db.models import Model, Prefetch, QuerySet
from django.shortcuts import get_object_or_404

import nh3
import posthoganalytics
from drf_spectacular.utils import extend_schema, extend_schema_field
from loginas.utils import is_impersonated_session
from opentelemetry import trace
from rest_framework import exceptions, permissions, serializers, viewsets
from rest_framework.decorators import action
from rest_framework.request import Request
from rest_framework.response import Response

from posthog import settings
from posthog.api import project_tags
from posthog.api.fields import OmittableBooleanField
from posthog.api.routing import TeamAndOrgViewSetMixin
from posthog.api.scoped_related_fields import OrgScopedPrimaryKeyRelatedField
from posthog.api.shared import ProjectBasicSerializer, TeamBasicSerializer
from posthog.caching.organization_serializer_cache import (
    ORG_SERIALIZER_CACHE_TTL_SECONDS,
    _org_serializer_cache_version,
)
from posthog.cloud_utils import get_cached_instance_license, is_cloud
from posthog.constants import INTERNAL_BOT_EMAIL_SUFFIX, AvailableFeature
from posthog.data_freshness import LOOKBACK_DAYS, QUIET_AFTER_DAYS, Freshness, get_organization_data_freshness
from posthog.event_usage import (
    exclude_internal_organization_from_crm,
    groups,
    report_organization_action,
    report_organization_deleted,
    report_organization_deletion_initiated,
)
from posthog.exceptions_capture import capture_exception
from posthog.helpers.email_utils import validate_display_name
from posthog.helpers.verified_domain_enforcement import VERIFIED_DOMAIN_REQUIRED_ERROR, domain_enforcement_admitted_q
from posthog.ip_restrictions import (
    MAX_IP_RESTRICTIONS,
    get_ip_blocked_organization_ids,
    get_restriction_client_ip,
    is_ip_allowed,
    validate_ip_restrictions,
)
from posthog.models import Organization, OrganizationIPRestrictions, User
from posthog.models.activity_logging.model_activity import ImpersonatedContext
from posthog.models.organization import OrganizationMembership, exclusive_membership_conflict
from posthog.models.organization_domain import OrganizationDomain
from posthog.models.organization_external_project_link import OrganizationExternalProjectLink
from posthog.models.tagged_item import TaggedItem
from posthog.models.team.team import Team
from posthog.models.uploaded_media import UploadedMedia
from posthog.permissions import (
    CREATE_ACTIONS,
    APIScopePermission,
    OrganizationAdminWritePermissions,
    OrganizationMemberPermissions,
    TimeSensitiveActionPermission,
    extract_organization,
    get_authenticator_scoped_organization_ids,
    request_subject,
)
from posthog.rate_limit import PostHogAIAccessRequestIPThrottle, PostHogAIAccessRequestUserThrottle
from posthog.rbac.migrations.rbac_feature_flag_migration import rbac_feature_flag_role_access_migration
from posthog.rbac.migrations.rbac_team_migration import rbac_team_access_control_migration
from posthog.tasks.email import send_posthog_ai_access_request
from posthog.user_permissions import UserPermissions, UserPermissionsSerializerMixin
from posthog.utils import get_safe_cache, safe_cache_set

from products.access_control.backend.models.role import Role
from products.access_control.backend.presentation.access_control import UserAccessControlSerializerMixin
from products.authorization.backend.facade import api as authorization
from products.authorization.backend.facade.contracts import Resource, Subject
from products.authorization.backend.facade.enums import Action
from products.authorization.backend.presentation.querysets import filter_projects
from products.legal_documents.backend.facade.api import SIGNED_BAA_ANNOTATION, annotate_signed_baa, has_signed_baa


class PremiumMultiorganizationPermission(permissions.BasePermission):
    """Require user to have all necessary premium features on their plan for create access to the endpoint."""

    message = "You must upgrade your PostHog plan to be able to create and manage multiple organizations."

    def has_permission(self, request: Request, view) -> bool:
        user = cast(User, request.user)
        if (
            view.action in CREATE_ACTIONS
            and (
                user.organization is None
                or not user.organization.is_feature_available(AvailableFeature.ORGANIZATIONS_PROJECTS)
            )
            and user.organizations.exists()
        ):
            return False
        return True


class OrganizationPermissionsWithDelete(OrganizationAdminWritePermissions):
    def has_object_permission(self, request: Request, view, object: Model) -> bool:
        if request.method in permissions.SAFE_METHODS:
            return True
        organization = extract_organization(object, view)
        return authorization.check(
            resource=Resource.organization(organization.id),
            action=Action.DELETE if request.method == "DELETE" else Action.EDIT,
            subject=request_subject(request),
        )


tracer = trace.get_tracer(__name__)


CacheField = Literal["teams", "projects"]
OrgCacheField = Literal["member_count"]


class OrganizationRoleScopedPrimaryKeyRelatedField(OrgScopedPrimaryKeyRelatedField):
    scope_field = "organization"


def _cached_org_serializer_field(cache_key: str, fetcher: Callable[[], Any]) -> Any:
    cached = get_safe_cache(cache_key)
    if cached is not None:
        return cached
    result = fetcher()
    safe_cache_set(cache_key, result, timeout=ORG_SERIALIZER_CACHE_TTL_SECONDS)
    return result


def _cached_per_user_org(field: CacheField, user_id: int, organization_id: str, fetcher: Callable[[], Any]) -> Any:
    version = _org_serializer_cache_version(organization_id)
    cache_key = f"org_serializer:{field}:{organization_id}:v{version}:{user_id}"
    return _cached_org_serializer_field(cache_key, fetcher)


def _fetch_member_count(organization: Organization) -> int:
    # The cache version is bumped on OrganizationMembership signals (see _INVALIDATION_SOURCES
    # below), so add/remove of members invalidates immediately. User.is_active flips and email
    # changes to/from INTERNAL_BOT_EMAIL_SUFFIX do NOT invalidate via signals — they rely on
    # ORG_SERIALIZER_CACHE_TTL_SECONDS (1h) as the staleness bound.
    return (
        OrganizationMembership.objects.exclude(user__email__endswith=INTERNAL_BOT_EMAIL_SUFFIX)
        .filter(user__is_active=True, organization=organization)
        .count()
    )


def _cached_per_org(field: OrgCacheField, organization_id: str, fetcher: Callable[[], Any]) -> Any:
    version = _org_serializer_cache_version(organization_id)
    cache_key = f"org_serializer:{field}:{organization_id}:v{version}"
    return _cached_org_serializer_field(cache_key, fetcher)


def _resolve_cached_user_id(serializer_context: dict[str, Any]) -> int | None:
    request = serializer_context.get("request")
    if request is None:
        return None
    user = getattr(request, "user", None)
    if user is None or not user.is_authenticated:
        return None
    return user.id


class OrganizationMemberNoticeActionSerializer(serializers.Serializer):
    label = serializers.CharField(max_length=40, help_text="Text on the button shown next to the notice.")  # type: ignore[assignment]
    url = serializers.URLField(
        max_length=2000,
        validators=[URLValidator(schemes=["http", "https"])],
        help_text="Link the button opens in a new tab. Must use http or https.",
    )


# Keep in sync with MEMBER_NOTICE_SANITIZE_CONFIG in OrganizationMemberNoticeMessage.tsx.
# Formatting and links only: no <link>, <style> or style attributes, since the notice renders inside the app shell.
MEMBER_NOTICE_ALLOWED_TAGS = {"a", "b", "br", "code", "em", "i", "li", "ol", "p", "s", "span", "strong", "u", "ul"}
MEMBER_NOTICE_ALLOWED_ATTRIBUTES = {"a": {"href", "title"}}
MEMBER_NOTICE_MAX_LENGTH = 1000

AI_DATA_PROCESSING_LOCKED_MESSAGE = (
    "AI data processing is locked for this organization by admin request. Contact PostHog support to change this."
)


def sanitize_member_notice_html(message: str) -> str:
    return nh3.clean(
        message,
        tags=MEMBER_NOTICE_ALLOWED_TAGS,
        attributes=MEMBER_NOTICE_ALLOWED_ATTRIBUTES,
        url_schemes={"http", "https", "mailto"},
        set_tag_attribute_values={"a": {"target": "_blank"}},
    ).strip()


class OrganizationMemberNoticeSerializer(serializers.Serializer):
    message = serializers.CharField(
        max_length=MEMBER_NOTICE_MAX_LENGTH,
        help_text="HTML shown in the banner. Supports formatting tags and links (<b>, <strong>, <i>, <em>, <u>, <s>, <code>, <br>, <p>, <span>, <ul>, <ol>, <li>, <a href>). Other tags, styles and scripts are removed.",
    )
    action = OrganizationMemberNoticeActionSerializer(
        required=False,
        allow_null=True,
        help_text="Optional link button shown on the right of the banner.",
    )

    def validate_message(self, value: str) -> str:
        sanitized = sanitize_member_notice_html(value)
        if not nh3.clean(sanitized, tags=set()).strip():
            raise serializers.ValidationError("The message has no text left after removing unsupported HTML.")
        # Sanitizing adds target and rel to links. Check the stored length too, so a saved notice always fits on resave.
        if len(sanitized) > MEMBER_NOTICE_MAX_LENGTH:
            raise serializers.ValidationError(
                f"The message is {len(sanitized) - MEMBER_NOTICE_MAX_LENGTH} characters too long once its links are formatted. Shorten it and save again."
            )
        return sanitized


@extend_schema_field(OrganizationMemberNoticeSerializer)
class OrganizationMemberNoticeField(serializers.JSONField):
    def to_internal_value(self, data: Any) -> dict[str, Any]:
        serializer = OrganizationMemberNoticeSerializer(data=data)
        serializer.is_valid(raise_exception=True)
        return serializer.validated_data


class OrganizationExternalProjectLinkSerializer(serializers.ModelSerializer):
    name = serializers.CharField(read_only=True, help_text="Name shown for the project in the project switcher.")
    url = serializers.URLField(read_only=True, help_text="Full URL of the project on the other PostHog instance.")

    class Meta:
        model = OrganizationExternalProjectLink
        fields = ("id", "name", "url")
        read_only_fields = fields


class OrganizationTeamBasicSerializer(TeamBasicSerializer):
    project_group = serializers.SerializerMethodField(
        help_text="The project group shown in the organization project switcher, or null if it has no group."
    )

    class Meta:
        model = Team
        fields = (*TeamBasicSerializer.Meta.fields, "project_group")
        read_only_fields = fields

    @extend_schema_field(serializers.CharField(allow_null=True))
    def get_project_group(self, team: Team) -> str | None:
        project = team.project
        if not hasattr(project, "prefetched_tags"):
            return None
        groups = project_tags.group_tags(tagged_item.tag.name for tagged_item in project.prefetched_tags)
        return min(groups).removeprefix(project_tags.PROJECT_GROUP_TAG_PREFIX) if groups else None


class OrganizationSerializer(
    serializers.ModelSerializer, UserPermissionsSerializerMixin, UserAccessControlSerializerMixin
):
    membership_level = serializers.SerializerMethodField()
    membership_joined_at = serializers.SerializerMethodField(
        help_text="When the requesting user joined this organization. Null if the user is not a member."
    )
    teams = serializers.SerializerMethodField()
    projects = serializers.SerializerMethodField()
    metadata = serializers.SerializerMethodField()
    member_count = serializers.SerializerMethodField()
    logo_media_id = OrgScopedPrimaryKeyRelatedField(
        queryset=UploadedMedia.objects.all(), required=False, allow_null=True
    )
    default_role_id = OrganizationRoleScopedPrimaryKeyRelatedField(
        queryset=Role.objects.all(),
        source="default_role",
        required=False,
        allow_null=True,
        help_text="ID of the role to automatically assign to new members joining the organization",
    )
    is_member_join_email_enabled = serializers.BooleanField(
        read_only=True,
        help_text="Legacy field; member-join emails are controlled per user in account notification settings.",
    )
    enforce_exclusive_membership = OmittableBooleanField(
        required=False,
        help_text="When True and the organization has member governance, its members can't belong to any other organization.",
    )
    member_notice = OrganizationMemberNoticeField(
        required=False,
        allow_null=True,
        help_text="Notice shown in a banner to every member of the organization. Set to null to remove it.",
    )
    has_signed_baa = serializers.SerializerMethodField(
        help_text="Whether the organization has a countersigned Business Associate Agreement on file. When true, AI training stays opted out and cannot be changed."
    )
    ip_restrictions = serializers.ListField(
        child=serializers.CharField(max_length=64),
        max_length=MAX_IP_RESTRICTIONS,
        required=False,
        allow_empty=True,
        help_text="IP addresses and CIDR blocks allowed to access this organization. Empty means every IP is allowed.",
    )
    ip_restrictions_enabled = serializers.BooleanField(
        required=False,
        help_text="When False, the IP allowlist is kept but not enforced.",
    )
    ip_restrictions_warning = serializers.SerializerMethodField(
        help_text="A warning when the current request's IP address is not in the saved allowlist.",
    )
    external_project_links = OrganizationExternalProjectLinkSerializer(
        many=True,
        read_only=True,
        help_text="Projects on other PostHog instances, such as another cloud region, shown in the project switcher. Set by PostHog staff.",
    )

    class Meta:
        model = Organization
        fields = [
            "id",
            "name",
            "slug",
            "logo_media_id",
            "created_at",
            "updated_at",
            "membership_level",
            "membership_joined_at",
            "plugins_access_level",
            "teams",
            "projects",
            "available_product_features",
            "is_member_join_email_enabled",
            "metadata",
            "customer_id",
            "enforce_2fa",
            "enforce_verified_domains",
            "enforce_exclusive_membership",
            "members_can_invite",
            "members_can_create_projects",
            "members_can_use_personal_api_keys",
            "members_can_see_org_members",
            "allow_publicly_shared_resources",
            "read_only_mcp_access",
            "member_notice",
            "member_count",
            "is_ai_data_processing_approved",
            "is_ai_data_processing_locked",
            "is_ai_training_opted_in",
            "is_ai_training_locked",
            "is_ai_training_cta_shown",
            "has_signed_baa",
            "default_anonymize_ips",
            "default_role_id",
            "is_active",
            "is_not_active_reason",
            "is_pending_deletion",
            "uses_most_specific_access_resolution",
            "ip_restrictions",
            "ip_restrictions_enabled",
            "ip_restrictions_warning",
            "external_project_links",
        ]
        read_only_fields = [
            "id",
            "ip_restrictions_warning",
            "external_project_links",
            "slug",
            "created_at",
            "updated_at",
            "membership_level",
            "membership_joined_at",
            "plugins_access_level",
            "teams",
            "projects",
            "available_product_features",
            "metadata",
            "customer_id",
            "member_count",
            "is_active",
            "is_not_active_reason",
            "is_pending_deletion",
            "is_ai_data_processing_locked",
            "is_ai_training_locked",
            "is_ai_training_cta_shown",
            "has_signed_baa",
            "uses_most_specific_access_resolution",
        ]
        extra_kwargs = {
            "name": {"help_text": "Name of the organization."},
            "slug": {
                "required": False,
            },  # slug is not required here as it's generated automatically for new organizations
        }

    def validate_name(self, value: str) -> str:
        return validate_display_name(value)

    def validate_logo_media_id(self, value: UploadedMedia | None) -> UploadedMedia | None:
        if value is None:
            return value
        if self.instance:
            if value.team.organization_id != self.instance.id:
                raise serializers.ValidationError("This media does not belong to this organization.")
        else:
            raise serializers.ValidationError("Cannot set logo media when creating an organization.")
        return value

    def create(self, validated_data: dict, *args: Any, **kwargs: Any) -> Organization:
        serializers.raise_errors_on_nested_writes("create", self, validated_data)
        user = self.context["request"].user
        if not user.is_human:
            raise exceptions.PermissionDenied("This account can't create organizations.")
        if conflict := exclusive_membership_conflict(user.id, None):
            raise exceptions.PermissionDenied(conflict.message)
        ip_restrictions = validated_data.pop("ip_restrictions", None)
        ip_restrictions_enabled = validated_data.pop("ip_restrictions_enabled", None)
        with transaction.atomic():
            organization, _, _ = Organization.objects.bootstrap(user, **validated_data)
            if ip_restrictions is not None or ip_restrictions_enabled is not None:
                # A brand-new organization has no paid features yet, so this rejects an allowlist the
                # plan does not cover instead of enforcing one nobody paid for. The atomic block rolls
                # the organization back with the rejection.
                if not organization.is_feature_available(AvailableFeature.IP_RESTRICTIONS):
                    raise serializers.ValidationError(
                        "You must upgrade your plan to configure IP restrictions.",
                        code="payment_required",
                    )
                organization._state.fields_cache["ip_restrictions_config"] = OrganizationIPRestrictions.objects.create(
                    organization=organization,
                    ip_restrictions=ip_restrictions or [],
                    enabled=True if ip_restrictions_enabled is None else ip_restrictions_enabled,
                )
        exclude_internal_organization_from_crm(organization, user)
        return organization

    def update(self, instance: Organization, validated_data: dict, *args: Any, **kwargs: Any) -> Organization:
        ip_restrictions = validated_data.pop("ip_restrictions", None)
        ip_restrictions_enabled = validated_data.pop("ip_restrictions_enabled", None)
        with transaction.atomic():
            # Support can lock AI off, another admin can toggle exclusive membership, and billing can change the
            # entitlements while this request is in flight. Read the stored values under a row lock so an approval
            # cannot slip past the lock, and so saving the stale instance cannot undo any of these changes.
            (
                instance.is_ai_data_processing_locked,
                instance.is_ai_data_processing_approved,
                instance.enforce_exclusive_membership,
                instance.available_product_features,
            ) = (
                # nosemgrep: hot-parent-row-select-for-update -- the organization row is the resource being changed
                Organization.objects.select_for_update()
                .filter(pk=instance.pk)
                .values_list(
                    "is_ai_data_processing_locked",
                    "is_ai_data_processing_approved",
                    "enforce_exclusive_membership",
                    "available_product_features",
                )
                .get()
            )
            self.validate_is_ai_data_processing_approved(validated_data.get("is_ai_data_processing_approved"))
            was_exclusive = instance.enforce_exclusive_membership
            if "enforce_exclusive_membership" in validated_data:
                self.validate_enforce_exclusive_membership(validated_data["enforce_exclusive_membership"])
            instance = super().update(instance, validated_data, *args, **kwargs)
            if instance.enforce_exclusive_membership != was_exclusive:
                transaction.on_commit(partial(self._capture_exclusive_membership_toggled, instance))
            if ip_restrictions is not None or ip_restrictions_enabled is not None:
                defaults: dict[str, Any] = {}
                if ip_restrictions is not None:
                    defaults["ip_restrictions"] = ip_restrictions
                if ip_restrictions_enabled is not None:
                    defaults["enabled"] = ip_restrictions_enabled
                config, created = OrganizationIPRestrictions.objects.get_or_create(
                    organization=instance, defaults=defaults
                )
                config = OrganizationIPRestrictions.objects.select_for_update().get(pk=config.pk)
                instance._state.fields_cache["ip_restrictions_config"] = config
                # Validation before save may have observed a policy another request has since changed.
                policy_attrs = {
                    "ip_restrictions" if key == "ip_restrictions" else "ip_restrictions_enabled": value
                    for key, value in defaults.items()
                }
                self._validate_ip_restrictions_access(policy_attrs)
                if not created:
                    for key, value in defaults.items():
                        setattr(config, key, value)
                    config.save(update_fields=[*defaults, "updated_at"])
        return instance

    def _capture_exclusive_membership_toggled(self, organization: Organization) -> None:
        user = cast(User, self.context["request"].user)
        posthoganalytics.capture(
            "organization exclusive membership toggled",
            distinct_id=str(user.distinct_id),
            properties={
                "enabled": organization.enforce_exclusive_membership,
                "organization_id": str(organization.id),
                "organization_name": organization.name,
                "user_role": self.get_membership_level(organization),
            },
            groups=groups(organization),
        )

    @tracer.start_as_current_span("organization_serializer.membership_level")
    def get_membership_level(self, organization: Organization) -> OrganizationMembership.Level | None:
        membership = self.user_permissions.organization_memberships.get(organization.pk)
        return OrganizationMembership.Level(membership.effective_level) if membership is not None else None

    @extend_schema_field(serializers.DateTimeField(allow_null=True))
    def get_membership_joined_at(self, organization: Organization) -> str | None:
        membership = self.user_permissions.organization_memberships.get(organization.pk)
        return membership.joined_at.isoformat() if membership is not None else None

    @extend_schema_field(OrganizationTeamBasicSerializer(many=True))
    @tracer.start_as_current_span("organization_serializer.teams")
    def get_teams(self, instance: Organization) -> list[dict[str, Any]]:
        user_id = _resolve_cached_user_id(self.context)
        if user_id is None:
            return self._fetch_visible_teams(instance)
        return _cached_per_user_org("teams", user_id, str(instance.id), lambda: self._fetch_visible_teams(instance))

    def _fetch_visible_teams(self, instance: Organization) -> list[dict[str, Any]]:
        # Typed as `User`, but anonymous and service principals also reach here. They hold no
        # membership, so they see no team.
        user: object = self.user_permissions.user
        if not isinstance(user, User) or user.pk is None:
            return []
        if (access := self.user_access_control) is not None:
            authorization.reuse_current_rules(access, self.user_permissions)
        visible_teams = (
            filter_projects(instance.teams.all(), organization_id=instance.id, subject=Subject(user_id=user.pk))
            .select_related("project")
            .prefetch_related(
                Prefetch(
                    "project__tagged_items",
                    queryset=TaggedItem.objects.select_related("tag"),
                    to_attr="prefetched_tags",
                )
            )
        )
        return list(OrganizationTeamBasicSerializer(visible_teams, context=self.context, many=True).data)

    @tracer.start_as_current_span("organization_serializer.projects")
    def get_projects(self, instance: Organization) -> list[dict[str, Any]]:
        user_id = _resolve_cached_user_id(self.context)
        if user_id is None:
            return self._fetch_visible_projects(instance)
        return _cached_per_user_org(
            "projects", user_id, str(instance.id), lambda: self._fetch_visible_projects(instance)
        )

    def _fetch_visible_projects(self, instance: Organization) -> list[dict[str, Any]]:
        visible_projects = instance.projects.filter(id__in=self.user_permissions.project_ids_visible_for_user)
        return list(ProjectBasicSerializer(visible_projects, context=self.context, many=True).data)

    @extend_schema_field(serializers.BooleanField())
    def get_has_signed_baa(self, instance: Organization) -> bool:
        # The list route annotates this in the organizations query. The single-organization
        # routes do not go through that queryset, so they fall back to one lookup.
        annotated = getattr(instance, SIGNED_BAA_ANNOTATION, None)
        if annotated is not None:
            return annotated
        return has_signed_baa(instance.id)

    @extend_schema_field(serializers.DictField(child=serializers.CharField()))
    def get_metadata(self, instance: Organization) -> dict[str, Union[str, int, object]]:
        return {
            "instance_tag": settings.INSTANCE_TAG,
        }

    def validate_members_can_invite(self, value: bool) -> bool:
        if self.instance and self.instance.members_can_invite != value:
            if not self.instance.is_feature_available(AvailableFeature.ORGANIZATION_INVITE_SETTINGS):
                raise serializers.ValidationError(
                    "You must upgrade your plan to configure who can send invites.",
                    code="payment_required",
                )
        return value

    def validate_members_can_create_projects(self, value: bool) -> bool:
        # Gated behind the organization invite settings entitlement for now (will move to a dedicated feature later).
        if self.instance and self.instance.members_can_create_projects != value:
            if not self.instance.is_feature_available(AvailableFeature.ORGANIZATION_INVITE_SETTINGS):
                raise serializers.ValidationError(
                    "You must upgrade your plan to configure who can create projects.",
                    code="payment_required",
                )
        return value

    def validate_enforce_2fa(self, value: bool | None) -> bool | None:
        if self.instance and self.instance.enforce_2fa != value:
            if not self.instance.is_feature_available(AvailableFeature.TWO_FACTOR_ENFORCEMENT):
                raise serializers.ValidationError(
                    "You must upgrade your plan to enforce 2FA.",
                    code="payment_required",
                )
        return value

    def _validate_ip_restrictions_access(self, attrs: dict[str, Any]) -> None:
        if not {"ip_restrictions", "ip_restrictions_enabled"}.intersection(attrs):
            return
        config = getattr(self.instance, "ip_restrictions_config", None) if self.instance else None
        enabled = attrs.get("ip_restrictions_enabled", config.enabled if config else True)
        restrictions = attrs.get("ip_restrictions", config.ip_restrictions if config else [])
        if not enabled or not restrictions:
            return
        request = self.context.get("request")
        request = getattr(request, "_request", request)
        if request is not None and is_impersonated_session(request):
            return
        ip = get_restriction_client_ip(request) if request is not None else None
        if ip is not None and is_ip_allowed(ip, restrictions):
            return
        field = "ip_restrictions" if "ip_restrictions" in attrs else "ip_restrictions_enabled"
        raise serializers.ValidationError(
            {
                field: (
                    f"This change would block your current IP address ({ip or 'unknown'}). "
                    "Include your current IP address in the allowlist before saving."
                )
            },
            code="would_block_self",
        )

    def validate(self, attrs: dict[str, Any]) -> dict[str, Any]:
        # A blocked admin gets through the domain gates only to use the escape hatch: turning
        # `enforce_verified_domains` off. Reject anything else they try to change on the way.
        request = self.context.get("request")
        if (
            self.instance
            and request
            and isinstance(request.user, User)
            and OrganizationDomain.objects.is_user_blocked_by_domain_enforcement(request.user, self.instance)
        ):
            if set(attrs) != {"enforce_verified_domains"} or attrs["enforce_verified_domains"]:
                raise exceptions.PermissionDenied(VERIFIED_DOMAIN_REQUIRED_ERROR, code="verified_domain_required")
        self._validate_ip_restrictions_access(attrs)
        return attrs

    def validate_enforce_verified_domains(self, value: bool | None) -> bool | None:
        # Only turning it on is gated. This setting denies access rather than prompting for setup, so
        # an organization that lost the entitlement or ended up misconfigured must always be able to
        # switch it off and let its members back in.
        if not value or not self.instance or self.instance.enforce_verified_domains == value:
            return value

        if not self.instance.is_feature_available(AvailableFeature.AUTOMATIC_PROVISIONING):
            raise serializers.ValidationError(
                "You must upgrade your plan to restrict members to verified domains.",
                code="payment_required",
            )

        if not OrganizationDomain.objects.is_domain_verified_for_organization(
            self.context["request"].user.email, self.instance
        ):
            raise serializers.ValidationError(
                "Your own email address isn't on a verified domain for this organization, so turning this on would lock you out. Verify the domain of your email address first.",
                code="would_block_self",
            )

        return value

    def validate_allow_publicly_shared_resources(self, value: bool) -> bool:
        if self.instance and self.instance.allow_publicly_shared_resources != value:
            if not self.instance.is_feature_available(AvailableFeature.ORGANIZATION_SECURITY_SETTINGS):
                raise serializers.ValidationError(
                    "You must upgrade your plan to configure public sharing settings.",
                    code="payment_required",
                )
        return value

    def validate_is_ai_data_processing_approved(self, value: bool | None) -> bool | None:
        if (
            self.instance
            and value
            and not self.instance.is_ai_data_processing_approved
            and self.instance.is_ai_data_processing_locked
        ):
            raise serializers.ValidationError(AI_DATA_PROCESSING_LOCKED_MESSAGE, code="locked")
        return value

    def validate_is_ai_training_opted_in(self, value: bool | None) -> bool | None:
        if self.instance and self.instance.is_ai_training_opted_in != value:
            if has_signed_baa(self.instance.id):
                raise serializers.ValidationError(
                    "Organizations with a signed BAA stay opted out of AI training. Contact PostHog support if you need to change this.",
                    code="locked",
                )
            if self.instance.is_ai_training_locked:
                raise serializers.ValidationError(
                    "AI training opt-in is locked for this organization and cannot be changed. Contact PostHog support if you need to update this setting.",
                    code="locked",
                )
        return value

    def validate_members_can_use_personal_api_keys(self, value: bool) -> bool:
        if self.instance and self.instance.members_can_use_personal_api_keys != value:
            if not self.instance.is_feature_available(AvailableFeature.ORGANIZATION_SECURITY_SETTINGS):
                raise serializers.ValidationError(
                    "You must upgrade your plan to configure personal API key permissions.",
                    code="payment_required",
                )
        return value

    def validate_enforce_exclusive_membership(self, value: bool) -> bool:
        turning_on = value and not (self.instance and self.instance.enforce_exclusive_membership)
        if turning_on and not (
            self.instance and self.instance.is_feature_available(AvailableFeature.MEMBER_GOVERNANCE)
        ):
            raise serializers.ValidationError(
                "You must upgrade your plan to limit members to this organization.",
                code="payment_required",
            )
        return value

    def validate_members_can_see_org_members(self, value: bool) -> bool:
        if self.instance and self.instance.members_can_see_org_members != value:
            if not self.instance.is_feature_available(AvailableFeature.ORGANIZATION_SECURITY_SETTINGS):
                raise serializers.ValidationError(
                    "You must upgrade your plan to configure member list visibility.",
                    code="payment_required",
                )
        return value

    @extend_schema_field(serializers.IntegerField())
    @tracer.start_as_current_span("organization_serializer.member_count")
    def get_member_count(self, organization: Organization) -> int:
        return _cached_per_org("member_count", str(organization.id), lambda: _fetch_member_count(organization))

    @extend_schema_field(serializers.CharField(allow_null=True))
    def get_ip_restrictions_warning(self, organization: Organization) -> str | None:
        if not organization.ip_restrictions_enabled:
            return None
        restrictions = organization.ip_restrictions
        if not restrictions:
            return None
        request = self.context.get("request")
        if request is None:
            return None
        request = getattr(request, "_request", request)
        if is_impersonated_session(request):
            return None
        ip = get_restriction_client_ip(request)
        if ip is not None and is_ip_allowed(ip, restrictions):
            return None
        return (
            f"Your current IP address ({ip or 'unknown'}) is not in this allowlist, "
            "so this session can no longer access PostHog. Ask another organization admin to update the list."
        )

    def _validate_ip_restrictions_entitlement(self) -> None:
        if self.instance and not self.instance.is_feature_available(AvailableFeature.IP_RESTRICTIONS):
            raise serializers.ValidationError(
                "You must upgrade your plan to configure IP restrictions.",
                code="payment_required",
            )

    def validate_ip_restrictions(self, value: list[str]) -> list[str]:
        if value and self.instance and self.instance.ip_restrictions != value:
            self._validate_ip_restrictions_entitlement()
        try:
            return validate_ip_restrictions(value)
        except ValueError as error:
            raise serializers.ValidationError(str(error))

    def validate_ip_restrictions_enabled(self, value: bool) -> bool:
        if value and self.instance and self.instance.ip_restrictions_enabled != value:
            self._validate_ip_restrictions_entitlement()
        return value

    def validate_read_only_mcp_access(self, value: bool) -> bool:
        if self.instance and self.instance.read_only_mcp_access != value:
            if not self.instance.is_feature_available(AvailableFeature.ORGANIZATION_SECURITY_SETTINGS):
                raise serializers.ValidationError(
                    "You must upgrade your plan to configure MCP access.",
                    code="payment_required",
                )
        return value

    @tracer.start_as_current_span("organization_serializer.to_representation")
    def to_representation(self, instance):
        request = self.context.get("request")
        if request is not None and str(instance.id) in get_ip_blocked_organization_ids(request):
            return {
                "id": str(instance.id),
                "name": instance.name,
                "slug": instance.slug,
                "membership_level": self.get_membership_level(instance),
                "teams": [],
                "projects": [],
            }
        return super().to_representation(instance)


class OrganizationAIAccessRequestResponseSerializer(serializers.Serializer):
    success = serializers.BooleanField(
        help_text="Whether the access request was accepted and the organization admins were notified."
    )


class OrganizationRemoveBlockedMembersResponseSerializer(serializers.Serializer):
    success = serializers.BooleanField(help_text="Whether verified-domain enforcement was turned on.")
    removed_members = serializers.IntegerField(
        help_text="How many members with an email outside the verified domains were removed from the organization. Owners are never removed."
    )


class DataFreshnessSourceSerializer(serializers.Serializer):
    data_source = serializers.CharField(
        help_text=(
            "The product this timestamp is about, as a `ProductKey` (e.g. `session_replay`, `logs`). "
            "Not an enum: products declare their own data sources, so the set grows without an API change."
        )
    )
    last_data_at = serializers.DateTimeField(
        help_text="When data of this kind last reached the project. Only sources with data inside the lookback window are listed."
    )


class DataFreshnessProjectSerializer(serializers.Serializer):
    team_id = serializers.IntegerField(help_text="ID of the project this freshness verdict is for.")
    freshness = serializers.ChoiceField(
        choices=[(freshness.value, freshness.value) for freshness in Freshness],
        help_text=(
            "`live` if data of any kind arrived within `quiet_after_days`, `stale` if none did, "
            "`never` if the project has never ingested anything at all."
        ),
    )
    last_data_at = serializers.DateTimeField(
        allow_null=True,
        help_text="When data of any kind last reached the project, or null if nothing arrived within the lookback window.",
    )
    sources = DataFreshnessSourceSerializer(many=True, help_text="Per-source breakdown, most recently active first.")


class OrganizationDataFreshnessSerializer(serializers.Serializer):
    results = DataFreshnessProjectSerializer(many=True, help_text="One entry per project the requesting user can see.")
    lookback_days = serializers.IntegerField(
        help_text="How many days back the check looks. Data older than this is not visible to the check."
    )
    quiet_after_days = serializers.IntegerField(
        help_text="How many days without data make a project or source count as quiet."
    )


@extend_schema(extensions={"x-product": "platform_features"})
class OrganizationViewSet(TeamAndOrgViewSetMixin, viewsets.ModelViewSet):
    scope_object = "organization"
    serializer_class = OrganizationSerializer
    permission_classes = [OrganizationPermissionsWithDelete, TimeSensitiveActionPermission]
    queryset = Organization.objects.none()
    lookup_field = "id"
    ordering = "-created_by"

    def dangerously_get_permissions(self):
        if self.action == "list":
            return [permission() for permission in [permissions.IsAuthenticated, APIScopePermission]]

        if self.action == "create":
            # Cannot use `OrganizationMemberPermissions` or `OrganizationAdminWritePermissions`
            # because they require an existing org, unneeded anyways because permissions are organization-based
            create_permissions = [
                permission()
                for permission in [permissions.IsAuthenticated, TimeSensitiveActionPermission, APIScopePermission]
            ]
            if not is_cloud():
                create_permissions.append(PremiumMultiorganizationPermission())

            return create_permissions

        if self.action in ["update", "partial_update"]:
            update_permissions = [
                permission()
                for permission in [
                    permissions.IsAuthenticated,
                    TimeSensitiveActionPermission,
                    APIScopePermission,
                    OrganizationAdminWritePermissions,
                ]
            ]

            if not is_cloud():
                update_permissions.append(PremiumMultiorganizationPermission())

            return update_permissions

        # Any org member may ask an admin to enable PostHog AI — enabling still requires admin.
        if self.action == "request_ai_access":
            return [
                permission()
                for permission in [permissions.IsAuthenticated, APIScopePermission, OrganizationMemberPermissions]
            ]

        # We don't override for other actions
        raise NotImplementedError()

    def safely_get_queryset(self, queryset) -> QuerySet:
        user = cast(User, self.request.user)
        # The serializer reads `ip_restrictions` for every organization in a list response. Load the
        # config up front so each row does not add its own reverse one-to-one query.
        queryset = (
            user.organizations.all().select_related("ip_restrictions_config").prefetch_related("external_project_links")
        )
        # Organization scopes only: these endpoints refuse a team-scoped credential outright in
        # `APIScopePermission`, so narrowing by its teams' organizations would only turn that 403 into a 404.
        if scoped_organizations := get_authenticator_scoped_organization_ids(self.request.successful_authenticator):
            queryset = queryset.filter(id__in=scoped_organizations)

        return annotate_signed_baa(queryset)

    def safely_get_object(self, queryset):
        return self.organization

    # Override base view as the "parent_query_dict" for an organization is the same as the organization itself
    @cached_property
    def organization(self) -> Organization:
        if not self.detail:
            raise AttributeError("Not valid for non-detail routes.")
        queryset = self.filter_queryset(self.get_queryset())
        lookup_value = self.kwargs[self.lookup_field]
        if lookup_value == "@current":
            organization = cast(User, self.request.user).organization
            if organization is None:
                raise exceptions.NotFound("Current organization not found.")
            return organization

        try:
            organization_id = UUID(lookup_value)
        except ValueError:
            raise exceptions.NotFound("Organization not found.")

        filter_kwargs = {self.lookup_field: organization_id}
        return get_object_or_404(queryset, **filter_kwargs)

    def perform_destroy(self, organization: Organization):
        from ee.billing.billing_manager import BillingManager
        from ee.billing.billing_types import BillingProvider

        # Check if bulk deletion operations are disabled via environment variable
        # Organizations contain teams, so we need to block organization deletion too
        if settings.DISABLE_BULK_DELETES:
            raise exceptions.ValidationError(
                "Organization deletion is temporarily disabled during database migration. Please try again later."
            )

        # Check if organization has an active billing subscription
        if is_cloud():
            license = get_cached_instance_license()
            if license:
                billing_manager = BillingManager(license)
                billing = billing_manager.get_billing(organization)
                if billing.get("has_active_subscription"):
                    if billing.get("billing_provider") == BillingProvider.VERCEL:
                        raise exceptions.ValidationError(
                            "Billing for this organization is managed by Vercel. "
                            "To end the subscription, uninstall the PostHog integration from your Vercel team, "
                            "then delete the organization. If you no longer have access to that Vercel team, "
                            "disconnect Vercel in Settings > Organization > Integrations instead."
                        )
                    raise exceptions.ValidationError(
                        "Cannot delete organization with an active subscription. "
                        "Please cancel your subscription first in the billing page."
                    )

        if organization.is_pending_deletion:
            raise exceptions.ValidationError("This organization is already being deleted.")

        user = cast(User, self.request.user)
        report_organization_deleted(user, organization)
        report_organization_deletion_initiated(user, organization)
        teams = list(organization.teams.only("id", "name").all())
        team_ids = [team.pk for team in teams]
        project_names = [team.name for team in teams]
        organization_id = organization.pk
        organization_name = organization.name

        # Mark as pending deletion
        organization.is_pending_deletion = True
        organization.save(update_fields=["is_pending_deletion"])

        # Hand off all deletion work (bulky postgres, batch exports, org/team records,
        # ClickHouse, email) to the durable Temporal workflow.
        from posthog.temporal.delete_teams.dispatch import start_delete_organization_workflow

        start_delete_organization_workflow(
            team_ids=team_ids,
            organization_id=str(organization_id),
            user_id=user.id,
            organization_name=organization_name,
            project_names=project_names,
        )

    def get_serializer_context(self) -> dict[str, Any]:
        return {
            **super().get_serializer_context(),
            "user_permissions": UserPermissions(cast(User, self.request.user)),
        }

    def _capture_organization_setting_events(self, request: Request) -> None:
        setting_events = [
            ("enforce_2fa", "organization 2fa enforcement toggled"),
            ("is_ai_data_processing_approved", "organization ai data processing consent toggled"),
            ("is_ai_training_opted_in", "organization ai training opt-in toggled"),
        ]

        fields_to_capture = [field for field, _ in setting_events if field in request.data]
        if not fields_to_capture:
            return

        organization = self.get_object()
        user = cast(User, request.user)
        user_role = user.organization_memberships.get(organization=organization).effective_level

        for field, event_name in setting_events:
            if field in request.data:
                posthoganalytics.capture(
                    event_name,
                    distinct_id=str(user.distinct_id),
                    properties={
                        "enabled": request.data[field],
                        "organization_id": str(organization.id),
                        "organization_name": organization.name,
                        "user_role": user_role,
                    },
                    groups=groups(organization),
                )

    def update(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        self._capture_organization_setting_events(request)

        # Set user context for activity logging
        with ImpersonatedContext(request):
            return super().update(request, *args, **kwargs)

    def partial_update(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        self._capture_organization_setting_events(request)

        # Set user context for activity logging
        with ImpersonatedContext(request):
            return super().partial_update(request, *args, **kwargs)

    def perform_create(self, serializer):
        # The new organization would sit outside the token's scope, so the token could never use it.
        if get_authenticator_scoped_organization_ids(self.request.successful_authenticator):
            raise exceptions.PermissionDenied(
                "Access limited to specific organizations can't create a new organization. "
                "Use an API key or connection with access to all organizations."
            )
        # Set user context for activity logging
        with ImpersonatedContext(self.request):
            super().perform_create(serializer)

    @extend_schema(exclude=True)
    @action(detail=True, methods=["post"])
    def migrate_access_control(self, request: Request, **kwargs) -> Response:
        organization = Organization.objects.get(id=kwargs["id"])
        self.check_object_permissions(request, organization)

        try:
            user = cast(User, request.user)
            report_organization_action(organization, "rbac_team_migration_started", {"user": user.distinct_id})

            rbac_team_access_control_migration(organization.id)
            rbac_feature_flag_role_access_migration(organization.id)

            report_organization_action(organization, "rbac_team_migration_completed", {"user": user.distinct_id})

        except Exception as e:
            report_organization_action(
                organization, "rbac_team_migration_failed", {"user": user.distinct_id, "error": str(e)}
            )
            capture_exception(e)
            return Response({"status": False, "error": "An internal error has occurred."}, status=500)

        return Response({"status": True})

    @extend_schema(request=None, responses={200: OrganizationAIAccessRequestResponseSerializer})
    @action(
        detail=True,
        methods=["post"],
        url_path="request_ai_access",
        throttle_classes=[PostHogAIAccessRequestUserThrottle, PostHogAIAccessRequestIPThrottle],
    )
    def request_ai_access(self, request: Request, **kwargs) -> Response:
        """Notify organization admins that a member is requesting PostHog AI be enabled."""
        organization = self.get_object()
        user = cast(User, request.user)

        # Nothing to request if PostHog AI is already enabled for the org.
        if organization.is_ai_data_processing_approved:
            raise exceptions.ValidationError("PostHog AI is already enabled for this organization.")

        if organization.is_ai_data_processing_locked:
            raise exceptions.ValidationError(AI_DATA_PROCESSING_LOCKED_MESSAGE, code="locked")

        # Members only — admins can enable PostHog AI themselves, so there's nobody to ask.
        resource, subject = Resource.organization(organization.id), request_subject(request)
        if not authorization.check(resource=resource, action=Action.VIEW, subject=subject) or authorization.check(
            resource=resource, action=Action.EDIT, subject=subject
        ):
            raise exceptions.PermissionDenied("Only members can request access; admins can enable PostHog AI directly.")

        send_posthog_ai_access_request.delay(
            organization_id=str(organization.id),
            requesting_user_id=user.id,
        )
        return Response({"success": True})

    @extend_schema(
        request=None,
        responses={200: OrganizationRemoveBlockedMembersResponseSerializer},
    )
    @action(detail=True, methods=["post"], url_path="remove_blocked_members_and_enforce_verified_domains")
    def remove_blocked_members_and_enforce_verified_domains(self, request: Request, **kwargs) -> Response:
        """
        Remove the members whose email domain is outside the organization's verified domains and turn
        `enforce_verified_domains` on, in one transaction. Owners are never removed; they keep gated
        access and can disable the setting themselves. Admin only.

        Use this only when the caller has confirmed the removals. To turn the setting on without
        touching memberships, PATCH `enforce_verified_domains` on the organization instead.
        """
        organization = self.organization
        self.check_object_permissions(request, organization)

        # Reuses the paygate and the would-block-self guard on the field's validator.
        serializer = self.get_serializer(organization, data={"enforce_verified_domains": True}, partial=True)
        serializer.is_valid(raise_exception=True)

        blocked = (
            organization.memberships.exclude(level=OrganizationMembership.Level.OWNER)
            .exclude(domain_enforcement_admitted_q(organization))
            .select_related("user")
        )

        removed = 0
        with transaction.atomic():
            for membership in blocked:
                membership.user.leave(organization=organization)
                removed += 1
            serializer.save()
        return Response({"success": True, "removed_members": removed})

    @extend_schema(request=None, responses={200: OrganizationDataFreshnessSerializer})
    @action(
        detail=True,
        methods=["GET"],
        url_path="teams/data_freshness",
        pagination_class=None,
        # A scope is only derived for `list` and `retrieve`, so without this the action reaches
        # APIScopePermission with no required scope and every personal API key is rejected.
        required_scopes=["organization:read"],
    )
    def data_freshness(self, request: Request, **kwargs) -> Response:
        """When each project in the organization last received data, broken down by kind of data."""
        organization = self.get_object()
        visible_teams = filter_projects(
            organization.teams.all(), organization_id=organization.id, subject=Subject(user_id=request.user.pk)
        ).only("id", "project_id", "ingested_event")
        results = get_organization_data_freshness(str(organization.id), list(visible_teams))
        return Response(
            OrganizationDataFreshnessSerializer(
                {
                    "results": results,
                    "lookback_days": LOOKBACK_DAYS,
                    "quiet_after_days": QUIET_AFTER_DAYS,
                }
            ).data
        )
