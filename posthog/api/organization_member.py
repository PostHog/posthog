from typing import Any, cast

from django.db.models import Exists, F, Model, OuterRef, Prefetch, QuerySet, TextChoices
from django.shortcuts import get_object_or_404

from django_otp.plugins.otp_totp.models import TOTPDevice
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiParameter, extend_schema, extend_schema_view
from opentelemetry import trace
from rest_framework import exceptions, mixins, serializers, viewsets
from rest_framework.decorators import action
from rest_framework.permissions import SAFE_METHODS, BasePermission
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.serializers import raise_errors_on_nested_writes

# Import from `.models`, not `.admin`. `social_django.admin` re-exports
# `UserSocialAuth` for convenience, but importing that module triggers
# `@admin.register(UserSocialAuth)` as a setup-time side effect — and
# `PostHogConfig.ready()` later wraps `admin.site._registry` with
# `LazyAdminRegistry`, throwing the registration away. `.models` is the
# semantically-correct source for the model class and keeps the setup-time
# admin-import surface as small as possible.
from social_django.models import UserSocialAuth

from posthog.api.routing import TeamAndOrgViewSetMixin
from posthog.api.shared import SearchMatchTypeSerializerMixin, UserBasicSerializer
from posthog.constants import INTERNAL_BOT_EMAIL_SUFFIX, AvailableFeature
from posthog.event_usage import groups
from posthog.helpers.trigram_search import (
    MAX_SEARCH_LENGTH,
    TrigramSearchField,
    apply_trigram_search,
    drop_similar_when_exact_exists,
    normalize_search_term,
)
from posthog.helpers.verified_domain_enforcement import domain_enforcement_admitted_q
from posthog.models import OrganizationMembership
from posthog.models.user import User, UserType
from posthog.models.webauthn_credential import WebauthnCredential
from posthog.organization_offboarding import OrganizationOffboarding
from posthog.permissions import (
    OrganizationAdminReadPermissions,
    TimeSensitiveActionPermission,
    extract_organization,
    get_request_reachable_organization_ids,
)
from posthog.utils import posthoganalytics

from products.access_control.backend.facade.subject_access_control import get_project_scoped_visible_membership_ids
from products.access_control.backend.presentation.access_control_organization_members import (
    OrganizationMemberProjectAccessViewSetMixin,
)

tracer = trace.get_tracer(__name__)

# Only index-backed orderings are allowed. `-joined_at` is served by the
# `(organization, -joined_at)` composite index; other fields would force a
# full scan + sort and can time out for large organizations.
# `joined_at` is not unique, so it cannot page on its own. Members who joined at
# the same time can repeat on one page and go missing from another.
ALLOWED_ORDERINGS: dict[str, tuple[str, str]] = {
    "joined_at": ("joined_at", "id"),
    "-joined_at": ("-joined_at", "-id"),
}
DEFAULT_ORDERING = "-joined_at"


def organization_members_base_queryset() -> QuerySet:
    """Active human organization memberships with their user prefetched.

    Shared base for organization-member listings (core admin view and the
    customer-analytics account view) so the exclusion and active-user filter
    stay in one place.
    """
    return (
        OrganizationMembership.objects.exclude(user__email__endswith=INTERNAL_BOT_EMAIL_SUFFIX)
        .filter(user__is_active=True, user__type=UserType.HUMAN)
        .select_related("user")
    )


class OrganizationMemberObjectPermissions(BasePermission):
    """Require organization admin level to change object, allowing everyone read AND delete."""

    message = "Your cannot edit other organization members."

    def has_object_permission(self, request: Request, view, membership: OrganizationMembership) -> bool:
        if request.method in SAFE_METHODS:
            return True
        organization = extract_organization(membership, view)
        requesting_membership: OrganizationMembership = OrganizationMembership.objects.get(
            user_id=cast(User, request.user).id,
            organization=organization,
        )
        try:
            requesting_membership.validate_update(membership)
        except exceptions.ValidationError:
            return False
        return True


class OrganizationMemberSerializer(SearchMatchTypeSerializerMixin, serializers.ModelSerializer):
    user = UserBasicSerializer(read_only=True)
    is_2fa_enabled = serializers.SerializerMethodField()
    has_social_auth = serializers.SerializerMethodField()
    last_login = serializers.DateTimeField(read_only=True)

    class Meta:
        model = OrganizationMembership
        fields = [
            "id",
            "user",
            "level",
            "joined_at",
            "updated_at",
            "is_2fa_enabled",
            "has_social_auth",
            "last_login",
            "search_match_type",
        ]
        read_only_fields = ["id", "joined_at", "updated_at"]

    def get_is_2fa_enabled(self, instance: OrganizationMembership) -> bool:
        # Uses prefetched relations to avoid N+1 queries
        user = instance.user
        has_totp = len(user.totpdevice_set.all()) > 0  # type: ignore[attr-defined]
        has_passkeys_for_2fa = bool(user.passkeys_enabled_for_2fa) and len(user.webauthn_credentials.all()) > 0
        return has_totp or has_passkeys_for_2fa

    def get_has_social_auth(self, instance: OrganizationMembership) -> bool:
        return len(instance.user.social_auth.all()) > 0

    def update(self, instance: OrganizationMembership, validated_data: dict[str, object]) -> OrganizationMembership:
        updated_membership = instance
        raise_errors_on_nested_writes("update", self, validated_data)
        requesting_membership: OrganizationMembership = OrganizationMembership.objects.get(
            organization=updated_membership.organization,
            user=self.context["request"].user,
        )
        for attr, value in validated_data.items():
            if attr == "level":
                requesting_membership.validate_update(
                    updated_membership, cast(OrganizationMembership.Level | None, value)
                )
            setattr(updated_membership, attr, value)
        updated_membership.save()
        return updated_membership


class OrganizationMemberGithubLoginSerializer(serializers.Serializer):
    github_login = serializers.CharField(
        allow_null=True,
        help_text=(
            "The member's GitHub username (login), resolved from their linked GitHub integration or OAuth "
            "identity. Null when the member has no GitHub identity linked."
        ),
    )


class MemberScopedApiKeySerializer(serializers.Serializer):
    name = serializers.CharField(help_text="The key's label.")
    last_used_at = serializers.DateTimeField(
        allow_null=True, help_text="When the key was last used. Null when it has never been used."
    )


class MemberScopedApiKeysSerializer(serializers.Serializer):
    has_keys = serializers.BooleanField(
        help_text="Whether the member has personal API keys that can reach this organization."
    )
    has_keys_active_last_week = serializers.BooleanField(
        help_text="Whether any of those keys was used in the last 7 days."
    )
    keys = MemberScopedApiKeySerializer(
        many=True,
        help_text="The member's personal API keys that are scoped to this organization, one of its projects, or everything.",
    )


class MemberOffboardingResourceKind(TextChoices):
    DASHBOARD = "dashboard", "Dashboard"
    INSIGHT = "insight", "Insight"
    NOTEBOOK = "notebook", "Notebook"
    RECORDING = "recording", "Session recording"
    SUBSCRIPTION = "subscription", "Subscription"
    ALERT = "alert", "Alert"
    MCP_SHARED_CONNECTION = "mcp_shared_connection", "Shared MCP connection"
    MCP_AGENT_GRANT = "mcp_agent_grant", "MCP connection shared with an agent"


class MemberOffboardingResourceSerializer(serializers.Serializer):
    id = serializers.CharField(help_text="Opaque identifier used to update this resource during offboarding.")
    resource_id = serializers.CharField(help_text="Identifier accepted by the resource’s own API.")
    kind = serializers.ChoiceField(
        choices=MemberOffboardingResourceKind.choices,
        help_text="The kind of public object, automated delivery, or MCP connection others rely on.",
    )
    name = serializers.CharField(help_text="The resource's display name.")
    team_id = serializers.IntegerField(help_text="Project containing the resource.")
    project_name = serializers.CharField(help_text="Name of the project containing the resource.")
    created_at = serializers.DateTimeField(
        allow_null=True, help_text="When the subscription was created, if applicable."
    )
    destination_type = serializers.CharField(
        required=False, allow_null=True, help_text="Subscription delivery channel: email, slack, or teams."
    )
    destination = serializers.CharField(
        required=False, allow_null=True, help_text="Subscription recipients, Slack channels, or safe webhook host."
    )
    agent_name = serializers.CharField(
        required=False,
        allow_null=True,
        help_text="Name of the agent that uses this MCP connection. Set only for MCP agent grants.",
    )
    server_url = serializers.CharField(
        required=False,
        allow_null=True,
        help_text="URL of the MCP server. Set only for MCP connections.",
    )
    icon_domain = serializers.CharField(
        required=False,
        allow_null=True,
        help_text="Brand domain for the MCP server's logo. Empty for custom servers. Set only for MCP connections.",
    )
    password_protected = serializers.BooleanField(help_text="Whether all active public links require a password.")
    url = serializers.CharField(allow_null=True, help_text="Project-scoped path to open the resource in PostHog.")


@extend_schema(extensions={"x-product": "platform_features"})
@extend_schema_view(
    list=extend_schema(
        parameters=[
            OpenApiParameter(
                name="order",
                type=OpenApiTypes.STR,
                location=OpenApiParameter.QUERY,
                required=False,
                enum=sorted(ALLOWED_ORDERINGS),
                description=f"Sort order. Defaults to `{DEFAULT_ORDERING}`.",
            ),
            OpenApiParameter(
                name="search",
                type=OpenApiTypes.STR,
                description="Match against member `first_name`, `last_name`, and `email`. Returns exact (case-insensitive substring) matches only; if no exact match exists, returns similar (fuzzy trigram — typos, prefix-as-you-type) matches instead. Each result's `search_match_type` is `exact` or `similar`. Capped at 200 characters.",
            ),
            OpenApiParameter(
                name="email_domain",
                type=OpenApiTypes.STR,
                description="Only return members whose email address is on this domain (case-insensitive).",
            ),
            OpenApiParameter(
                name="outside_verified_domains",
                type=OpenApiTypes.BOOL,
                description="When `true`, only return members whose email domain is not one of the organization's verified domains — the members who would lose access under verified-domain enforcement.",
            ),
            OpenApiParameter(
                name="levels",
                type=OpenApiTypes.STR,
                description="Comma-separated membership levels to return, e.g. `1,8`. Levels are 1 member, 8 admin, 15 owner.",
            ),
        ],
    ),
)
class OrganizationMemberViewSet(
    TeamAndOrgViewSetMixin,
    OrganizationMemberProjectAccessViewSetMixin,
    mixins.DestroyModelMixin,
    mixins.UpdateModelMixin,
    mixins.ListModelMixin,
    viewsets.GenericViewSet,
):
    scope_object = "organization_member"
    serializer_class = OrganizationMemberSerializer
    permission_classes = [OrganizationMemberObjectPermissions, TimeSensitiveActionPermission]
    queryset = (
        organization_members_base_queryset()
        .prefetch_related(
            Prefetch(
                "user__totpdevice_set",
                queryset=TOTPDevice.objects.filter(confirmed=True),
            ),
            Prefetch("user__social_auth", queryset=UserSocialAuth.objects.all()),
            Prefetch(
                "user__webauthn_credentials",
                queryset=WebauthnCredential.objects.filter(verified=True),
            ),
        )
        .annotate(last_login=F("user__last_login"))
    )
    lookup_field = "user__uuid"

    def safely_get_object(self, queryset):
        lookup_value = self.kwargs[self.lookup_field]
        if lookup_value == "@me":
            return queryset.get(user=self.request.user)
        filter_kwargs = {self.lookup_field: lookup_value}
        return get_object_or_404(queryset, **filter_kwargs)

    @tracer.start_as_current_span("OrganizationMemberViewSet.list")
    def list(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        response = super().list(request, *args, **kwargs)
        if request.query_params.get("search"):
            data = response.data if isinstance(response.data, dict) else {}
            results_len = data.get("count", len(data.get("results", [])))
            span = trace.get_current_span()
            span.set_attribute("organization_member.search.result_count", results_len)
            span.set_attribute("organization_member.search.empty", results_len == 0)
        return response

    @staticmethod
    @tracer.start_as_current_span("OrganizationMemberViewSet._apply_search")
    def _apply_search(queryset: QuerySet, search: str) -> QuerySet:
        return apply_trigram_search(
            queryset,
            search,
            span_prefix="organization_member.search",
            fields=(
                TrigramSearchField("user__first_name"),
                TrigramSearchField("user__last_name"),
                TrigramSearchField("user__email"),
            ),
            tiebreakers=("user__first_name", "id"),
        )

    def safely_get_queryset(self, queryset) -> QuerySet:
        organization = self.organization
        if not organization.members_can_see_org_members:
            requesting_membership = OrganizationMembership.objects.filter(
                organization=organization, user_id=cast(User, self.request.user).id
            ).first()
            if requesting_membership is None:
                queryset = queryset.filter(user_id=cast(User, self.request.user).id)
            elif requesting_membership.effective_level < OrganizationMembership.Level.ADMIN:
                # Restricted members only see themselves and members of their projects
                visible_membership_ids = get_project_scoped_visible_membership_ids(organization, requesting_membership)
                if visible_membership_ids is not None:
                    queryset = queryset.filter(id__in=visible_membership_ids)

        if self.action == "list":
            params = self.request.GET.dict()

            if "email" in params:
                queryset = queryset.filter(user__email=params["email"])

            if "email_domain" in params:
                queryset = queryset.filter(user__email__iendswith=f"@{params['email_domain']}")

            if params.get("outside_verified_domains") == "true":
                queryset = queryset.exclude(domain_enforcement_admitted_q(organization))

            if "levels" in params:
                try:
                    levels = [int(level) for level in params["levels"].split(",") if level]
                except ValueError:
                    raise serializers.ValidationError({"levels": "Must be a comma-separated list of integers."})
                queryset = queryset.with_effective_level().filter(resolved_level__in=levels)

            if "updated_after" in params:
                queryset = queryset.filter(updated_at__gt=params["updated_after"])

            search = self.request.GET.get("search", "")
            if len(search) > MAX_SEARCH_LENGTH:
                raise serializers.ValidationError(
                    {"search": f"Search query must be {MAX_SEARCH_LENGTH} characters or fewer."}
                )
            # Normalize before deciding so whitespace-only queries fall through to default
            # ordering rather than reaching `_apply_search` and returning the queryset
            # without any order applied.
            if normalize_search_term(search):
                queryset = self._apply_search(queryset, search)
            else:
                order = self.request.GET.get("order") or DEFAULT_ORDERING
                queryset = queryset.order_by(*ALLOWED_ORDERINGS.get(order, ALLOWED_ORDERINGS[DEFAULT_ORDERING]))

        return queryset

    def filter_queryset(self, queryset: QuerySet) -> QuerySet:
        return drop_similar_when_exact_exists(super().filter_queryset(queryset))

    def perform_destroy(self, instance: Model):
        instance = cast(OrganizationMembership, instance)
        requesting_user = cast(User, self.request.user)
        removed_user = cast(User, instance.user)

        is_self_removal = requesting_user.id == removed_user.id

        posthoganalytics.capture(
            distinct_id=str(requesting_user.distinct_id),
            event="organization member removed",
            properties={
                "removed_member_id": removed_user.distinct_id,
                "removed_by_id": requesting_user.distinct_id,
                "organization_id": instance.organization_id,
                "organization_name": instance.organization.name,
                "removal_type": "self_removal" if is_self_removal else "removed_by_other",
                "removed_email": removed_user.email,
                "removed_user_id": removed_user.id,
            },
            groups=groups(instance.organization),
        )

        instance.user.leave(organization=instance.organization)

    @extend_schema(
        operation_id="members_in_other_organizations_list",
        description="Members of this organization who also belong to at least one other organization. Admins and owners only, on plans with member governance.",
        responses=UserBasicSerializer(many=True),
    )
    @action(
        detail=False,
        methods=["get"],
        url_path="in_other_organizations",
        required_scopes=["organization_member:read"],
        permission_classes=[OrganizationAdminReadPermissions],
    )
    def in_other_organizations(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        if not self.organization.is_feature_available(AvailableFeature.MEMBER_GOVERNANCE):
            raise exceptions.PermissionDenied("Member governance is not available for this organization.")
        if get_request_reachable_organization_ids(request) is not None:
            # Other memberships lie outside the organizations a scoped credential may reach.
            raise exceptions.PermissionDenied(
                "This report isn't available to API keys or tokens limited to specific organizations."
            )
        organization_id = self.organization.id
        users = (
            User.objects.filter(
                pk__in=organization_members_base_queryset().filter(organization_id=organization_id).values("user_id")
            )
            .filter(
                Exists(
                    OrganizationMembership.objects.filter(user_id=OuterRef("id")).exclude(
                        organization_id=organization_id
                    )
                )
            )
            .order_by("email", "id")
        )
        page = self.paginate_queryset(users)
        return self.get_paginated_response(UserBasicSerializer(page, many=True).data)

    @extend_schema(
        operation_id="members_offboarding_preview_retrieve", responses=MemberOffboardingResourceSerializer(many=True)
    )
    @action(detail=True, methods=["get"], required_scopes=["organization_member:write"], pagination_class=None)
    def offboarding_preview(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        instance = cast(OrganizationMembership, self.get_object())
        requesting_membership = OrganizationMembership.objects.get(
            user_id=cast(User, request.user).id,
            organization=instance.organization,
        )
        requesting_membership.validate_update(instance)
        offboarding = OrganizationOffboarding(instance)
        # Leaving keeps your links and subscriptions as they are, so there is nothing to review, but it still
        # removes your MCP connections.
        resources = offboarding.mcp_connections() if instance.user_id == request.user.id else offboarding.resources()
        return Response(MemberOffboardingResourceSerializer(resources, many=True).data)

    @extend_schema(responses=OrganizationMemberGithubLoginSerializer)
    @action(detail=True, methods=["get"], url_path="github_login", required_scopes=["organization_member:read"])
    def github_login(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        instance = cast(OrganizationMembership, self.get_object())
        return Response({"github_login": instance.user.get_github_login()})

    @extend_schema(responses=MemberScopedApiKeysSerializer)
    @action(detail=True, methods=["get"])
    def scoped_api_keys(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        instance = cast(OrganizationMembership, self.get_object())
        return Response(MemberScopedApiKeysSerializer(instance.get_scoped_api_keys()).data)
