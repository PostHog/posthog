import time
from collections.abc import Iterable
from typing import Any, cast

from django.conf import settings
from django.core.cache import cache
from django.db import IntegrityError, transaction
from django.db.models import QuerySet
from django.utils import timezone

import structlog
from drf_spectacular.utils import extend_schema_field
from rest_framework import response, serializers, status, viewsets
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.request import Request

from posthog.api.documentation import extend_schema
from posthog.api.routing import TeamAndOrgViewSetMixin
from posthog.api.shared import UserBasicSerializer
from posthog.api.utils import action
from posthog.auth import PersonalAPIKeyAuthentication, SessionAuthentication
from posthog.exceptions import InsufficientScope
from posthog.helpers.impersonation import is_impersonated
from posthog.llm.wizard_blocklist import WIZARD_BLOCKED_DETAIL
from posthog.models import Organization, Team, User
from posthog.models.project_secret_api_key import ProjectSecretAPIKey, RevokedTeamSecretToken
from posthog.models.utils import ai_credential_value, generate_random_token_secret, hash_key_value, mask_key_value
from posthog.oauth_provenance import is_id_jag_origin_request
from posthog.permissions import (
    TeamMemberStrictManagementPermission,
    TimeSensitiveActionPermission,
    request_subject,
    scopes_caller_lacks,
)
from posthog.scopes.catalog import API_SCOPE_ACTIONS, API_SCOPE_OBJECTS
from posthog.scopes.exposure import INTERNAL_API_SCOPE_OBJECTS
from posthog.scopes.project_secret_api_key import PROJECT_SECRET_API_KEY_ALLOWED_API_SCOPE_ACTION
from posthog.session.reauth import reauth_is_fresh
from posthog.settings import EE_AVAILABLE
from posthog.tasks.email import send_project_secret_api_key_exposed
from posthog.utils import get_trusted_client_ip

from products.access_control.backend.facade.user_access_control import UserAccessControl
from products.authorization.backend.facade import api as authorization
from products.authorization.backend.facade.contracts import Resource
from products.authorization.backend.facade.enums import Action, ResourceType
from products.security.backend.facade.api import access_refused as security_access_refused
from products.security.backend.facade.contracts import SubjectInput as SecuritySubject
from products.security.backend.facade.enums import Surface as SecuritySurface

if EE_AVAILABLE:
    from ee.billing.grants import BillingEntitlement, effective_billing_grants

logger = structlog.get_logger(__name__)

MAX_PROJECT_SECRET_API_KEYS_PER_TEAM = 100
AI_OBSERVABILITY_GRANT_RESOURCES = (ResourceType.DATASET, ResourceType.EVALUATION, ResourceType.LLM_ANALYTICS)


def _enforce_caller_holds_scopes(request: Request, scopes: Iterable[str]) -> None:
    """A project secret API key outlives the credential that issued it, so a scoped caller must not
    issue one with scopes it lacks."""
    missing = scopes_caller_lacks(request, scopes)
    if missing:
        raise InsufficientScope(
            missing,
            detail="Your API key or OAuth token can only issue a project secret API key with scopes it has. "
            f"Use a key or token that has these scopes: {', '.join(missing)}.",
        )


def _enforce_caller_may_grant_billing_read(request: Request, organization: Organization, scopes: Iterable[str]) -> None:
    """A key with billing:read reads its project's usage and share of the organization's spend. Only
    someone with full access to the organization's billing may grant it."""
    if "billing:read" not in scopes:
        return
    if not EE_AVAILABLE:
        raise PermissionDenied("The billing:read scope needs PostHog's enterprise billing, which this instance lacks.")
    user = request.user if isinstance(request.user, User) else None
    grants = effective_billing_grants(
        organization=organization, user=user, authenticator=getattr(request, "successful_authenticator", None)
    )
    if BillingEntitlement.FULL_ACCESS.value not in grants.entitlements:
        raise PermissionDenied(
            "Only someone with full access to the organization's billing can give a project secret API key "
            "the billing:read scope."
        )


def _enforce_caller_may_grant_business_knowledge_read(request: Request, team: Team, scopes: Iterable[str]) -> None:
    """A key reads business knowledge with no user to check, so the access rules that apply to people
    run here, on the person who grants the scope."""
    if "business_knowledge:read" not in scopes:
        return
    # The parent project owns the knowledge, so its rules decide for every environment.
    access = UserAccessControl(
        user=cast(User, request.user), team=team.parent_team or team, organization_id=str(team.organization_id)
    )
    if not access.check_access_level_for_resource("business_knowledge", "viewer"):
        raise PermissionDenied(
            "You need access to business knowledge in this project to give a project secret API key "
            "the business_knowledge:read scope."
        )


ID_JAG_CANNOT_ISSUE_KEYS = (
    "ID-JAG tokens can't create or roll project secret API keys, because a key outlives the token. "
    "Sign in to PostHog with OAuth to manage keys."
)

IMPERSONATION_CANNOT_ISSUE_KEYS = (
    "You can't create, roll or widen a project secret API key while impersonating, "
    "because the key keeps working after impersonation ends."
)


STALE_SESSION_CANNOT_ISSUE_KEYS = "Confirm it's you before you create, roll or add scopes to a project secret API key."

TOKEN_CANNOT_ISSUE_KEYS = (
    "Use the PostHog app to create or roll a project secret API key, or to add scopes to one. "
    "API keys and tokens can't do this."
)


def _session_reauthed_for_key_issue(request: Request) -> bool:
    requested_at = request.session.get(settings.SESSION_KEY_ISSUE_REAUTH_REQUESTED_AT_KEY)
    if requested_at is None:
        return False
    last_reauth_at = request.session.get(settings.SESSION_LAST_REAUTH_AT_KEY)
    if last_reauth_at is None:
        return False
    return last_reauth_at > requested_at and reauth_is_fresh(request.session)


def _enforce_caller_may_issue_key(request: Request) -> None:
    if is_impersonated(request):
        raise PermissionDenied(IMPERSONATION_CANNOT_ISSUE_KEYS)
    if not isinstance(request.successful_authenticator, SessionAuthentication):
        raise PermissionDenied(TOKEN_CANNOT_ISSUE_KEYS)
    if not _session_reauthed_for_key_issue(request):
        request.session[settings.SESSION_KEY_ISSUE_REAUTH_REQUESTED_AT_KEY] = time.time()
        raise PermissionDenied(STALE_SESSION_CANNOT_ISSUE_KEYS, code="sensitive_action_required_reauth")


def _claim_session_reauth(request: Request) -> None:
    assert isinstance(request.successful_authenticator, SessionAuthentication)
    assert _session_reauthed_for_key_issue(request)
    assert request.session.session_key is not None
    requested_at = request.session.pop(settings.SESSION_KEY_ISSUE_REAUTH_REQUESTED_AT_KEY)
    claim_key = f"project_secret_api_key_reauth_claim:{request.session.session_key}:{requested_at}"
    if not cache.add(claim_key, True, timeout=settings.SESSION_FRESH_REAUTH_AGE):
        request.session[settings.SESSION_KEY_ISSUE_REAUTH_REQUESTED_AT_KEY] = time.time()
        raise PermissionDenied(STALE_SESSION_CANNOT_ISSUE_KEYS, code="sensitive_action_required_reauth")


def _enforce_caller_may_grant_scopes(request: Request, view: "ProjectSecretAPIKeyViewSet", scopes: list[str]) -> None:
    # A key has no expiry and no owner, so it keeps working after the identity provider revokes the agent or
    # deprovisions the person. Every route that creates, rolls or widens a key calls this function.
    if is_id_jag_origin_request(request):
        raise PermissionDenied(ID_JAG_CANNOT_ISSUE_KEYS)
    _enforce_caller_holds_scopes(request, scopes)
    _enforce_caller_may_grant_billing_read(request, view.team.organization, scopes)
    _enforce_caller_may_grant_business_knowledge_read(request, view.team, scopes)
    for resource_type in AI_OBSERVABILITY_GRANT_RESOURCES:
        for scope_action, required_action, level in (("read", Action.VIEW, "viewer"), ("write", Action.EDIT, "editor")):
            scope = f"{resource_type}:{scope_action}"
            if scope in scopes and not authorization.check(
                resource=Resource(type=resource_type, project_id=view.team.id),
                action=required_action,
                subject=request_subject(request),
            ):
                raise PermissionDenied(f"You need {level} access in this project to grant {scope}.")


def _enforce_gateway_bans(request: Request, team) -> None:
    """A phs_ key reaches the gateway with no user attached, so the user bans that
    other gateway credential paths enforce run here, when the scope is granted."""
    user = cast(User, request.user)
    try:
        refused = security_access_refused(
            SecuritySubject(
                email=user.email,
                user_uuid=str(user.uuid),
                organization_ids=(str(team.organization_id),),
                ip=get_trusted_client_ip(getattr(request, "_request", request)),
            ),
            SecuritySurface.AI_GATEWAY,
            call_site="project_secret_api_key",
        )
    except Exception:
        logger.exception("security_access_check_site_failed", call_site="project_secret_api_key")
        refused = False
    if refused:
        raise PermissionDenied(WIZARD_BLOCKED_DETAIL)


class ProjectSecretAPIKeySerializer(serializers.ModelSerializer):
    value = serializers.SerializerMethodField(method_name="get_key_value", read_only=True)
    scopes = serializers.ListField(
        child=serializers.CharField(required=True),
        allow_empty=False,
        help_text=(
            "Project-wide API scopes granted to this key. Project secret API keys do not honor object-level "
            "access controls, so a scope can access resources of that type even when per-resource RBAC would "
            "hide them from an individual user."
        ),
    )
    created_by = UserBasicSerializer(read_only=True)
    ai_credential = serializers.SerializerMethodField(
        help_text=(
            "Value the AI gateway stamps as $ai_credential on generations made with this key, so gateway "
            "spend can be grouped by key. Derived from the key's hash, so it changes when the key is rolled."
        ),
    )

    class Meta:
        model = ProjectSecretAPIKey
        fields = [
            "id",
            "label",
            "value",
            "mask_value",
            "created_at",
            "created_by",
            "last_used_at",
            "last_rolled_at",
            "scopes",
            "ai_credential",
        ]
        read_only_fields = [
            "id",
            "mask_value",
            "created_at",
            "created_by",
            "last_used_at",
            "last_rolled_at",
        ]

    def get_key_value(self, obj: ProjectSecretAPIKey) -> str:
        return getattr(obj, "_value", None)  # type: ignore

    @extend_schema_field(serializers.CharField(allow_null=True))
    def get_ai_credential(self, obj: ProjectSecretAPIKey) -> str | None:
        return ai_credential_value(obj.secure_value) if obj.secure_value else None

    def validate_scopes(self, scopes: list[str]) -> list[str]:
        allowed = set(PROJECT_SECRET_API_KEY_ALLOWED_API_SCOPE_ACTION)
        # Staff grant llm_gateway:read; a key that already holds it stays saveable by any admin.
        holds_gateway_scope = self.instance is not None and "llm_gateway:read" in (self.instance.scopes or [])
        if holds_gateway_scope or self.context["request"].user.is_staff:
            allowed.add(("llm_gateway", "read"))

        for scope in scopes:
            if scope == "*":
                raise serializers.ValidationError(
                    "Wildcard scope '*' is not allowed for project API keys. Please specify explicit scopes."
                )
            scope_parts = scope.split(":")
            if (
                len(scope_parts) != 2
                or scope_parts[0] not in API_SCOPE_OBJECTS
                or scope_parts[0] in INTERNAL_API_SCOPE_OBJECTS
                or scope_parts[1] not in API_SCOPE_ACTIONS
            ):
                raise serializers.ValidationError(f"Invalid scope: {scope}")

            if (scope_parts[0], scope_parts[1]) not in allowed:
                allowed_scopes = ", ".join(f"{obj}:{action}" for obj, action in sorted(allowed))
                raise serializers.ValidationError(
                    f"Scope '{scope}' can not be assigned to a project secret API key. Allowed scopes: {allowed_scopes}"
                )

        # An update may keep or remove a scope the caller lacks, because only an added scope widens the key.
        existing = set(self.instance.scopes or []) if self.instance is not None else set()
        added = [scope for scope in scopes if scope not in existing]
        # Renaming a key or narrowing its scopes issues nothing, so only creating or widening one is gated.
        self._issues_key = self.instance is None or bool(added)
        if self._issues_key:
            _enforce_caller_may_issue_key(self.context["request"])
        _enforce_caller_may_grant_scopes(self.context["request"], self.context["view"], added)
        if "llm_gateway:read" in added:
            _enforce_gateway_bans(self.context["request"], self.context["view"].team)
        return scopes

    def to_representation(self, instance):
        ret = super().to_representation(instance)
        ret["scopes"] = ret["scopes"] or []
        return ret

    def create(self, validated_data: dict, **kwargs) -> ProjectSecretAPIKey:
        user = self.context["request"].user
        team = self.context["view"].team
        count = ProjectSecretAPIKey.objects.filter(team=team).count()
        if count >= MAX_PROJECT_SECRET_API_KEYS_PER_TEAM:
            raise serializers.ValidationError(
                f"You can only have {MAX_PROJECT_SECRET_API_KEYS_PER_TEAM} project secret API keys. Remove an existing key before creating a new one."
            )

        key_value = generate_random_token_secret()
        masked_key_value = mask_key_value(key_value)
        secure_key_value = hash_key_value(key_value)
        try:
            with transaction.atomic():
                project_secret_api_key = ProjectSecretAPIKey.objects.create(
                    team=team,
                    secure_value=secure_key_value,
                    mask_value=masked_key_value,
                    created_by=cast(User, user),
                    label=validated_data["label"],
                    scopes=validated_data["scopes"],
                )
                _claim_session_reauth(self.context["request"])
            project_secret_api_key._value = key_value  # type: ignore
            return project_secret_api_key
        except IntegrityError as e:
            if "unique_team_label" in str(e):
                raise ValidationError(f"Project secret API key with label '{validated_data['label']}' already exists.")
            raise

    def update(self, instance: ProjectSecretAPIKey, validated_data: dict) -> ProjectSecretAPIKey:
        with transaction.atomic():
            instance = super().update(instance, validated_data)
            if getattr(self, "_issues_key", False):
                _claim_session_reauth(self.context["request"])
        return instance

    def roll(self, project_secret_api_key: ProjectSecretAPIKey) -> ProjectSecretAPIKey:
        key_value = generate_random_token_secret()
        masked_key_value = mask_key_value(key_value)
        secure_key_value = hash_key_value(key_value)

        project_secret_api_key = super().update(
            project_secret_api_key,
            {"secure_value": secure_key_value, "mask_value": masked_key_value, "last_rolled_at": timezone.now()},
        )
        project_secret_api_key._value = key_value  # type: ignore

        return project_secret_api_key


def roll_project_secret_api_key_and_notify(project_secret_api_key: ProjectSecretAPIKey, more_info: str) -> None:
    """Single entry point for exposure-driven rolls: GitHub secret scanning, the public
    leaked-key report, and the Django admin console.

    The key is rolled even when no admin can be emailed: invalidating the leaked value
    takes priority over notification delivery. A value that also serves as the team's
    conversations widget signing secret gets that secret replaced too, and the old hash
    is recorded in RevokedTeamSecretToken, so this is only for exposures, not for a
    routine roll.
    """
    # Lazy: conversations imports posthog.api modules at load time.
    from products.conversations.backend.services.signing_secrets import (
        SigningSecretRetirement,
        retire_leaked_signing_secret,
    )

    old_mask_value = project_secret_api_key.mask_value or ""
    old_secure_value = project_secret_api_key.secure_value
    retirement = SigningSecretRetirement(replaced=False, grace_window_ended=False)
    # One transaction: once the roll commits, the old hash is gone from the PSAK, so a
    # retried report could never retire a signing secret still carrying the leaked value.
    with transaction.atomic():
        serializer = ProjectSecretAPIKeySerializer(instance=project_secret_api_key)
        serializer.roll(project_secret_api_key)
        if old_secure_value is not None:
            team_id = project_secret_api_key.team_id
            # The leaked value must stop verifying widget identity too: migration 0056 copied
            # legacy team tokens into SigningSecret, so a never-rotated team still holds it there.
            retirement = retire_leaked_signing_secret(team_id, old_secure_value, old_mask_value)
            # Recorded so a rerun of the #63111 backfill cannot re-mint a mirror row for a
            # plaintext column value whose rolled PSAK no longer carries its hash. Only the
            # backfill creates keys without a creator, so created_by marks the migrated
            # mirrors; an ordinary PSAK's hash never matches a column value, and recording
            # it would fill the table with rows the backfill rerun can never match.
            if project_secret_api_key.created_by_id is None:
                RevokedTeamSecretToken.objects.for_team(team_id).get_or_create(
                    team_id=team_id, secure_value=old_secure_value
                )
    send_project_secret_api_key_exposed(
        project_secret_api_key.team_id,
        project_secret_api_key.id,
        old_mask_value,
        more_info,
        signing_secret_replaced=retirement.replaced,
        grace_window_ended=retirement.grace_window_ended,
    )


@extend_schema(extensions={"x-product": "core"})
class ProjectSecretAPIKeyViewSet(TeamAndOrgViewSetMixin, viewsets.ModelViewSet):
    scope_object = "project"
    scope_object_write_actions = ["create", "update", "partial_update", "patch", "destroy", "roll"]
    lookup_field = "id"
    serializer_class = ProjectSecretAPIKeySerializer
    permission_classes = [TimeSensitiveActionPermission, TeamMemberStrictManagementPermission]
    authentication_classes = [PersonalAPIKeyAuthentication, SessionAuthentication]

    queryset = ProjectSecretAPIKey.objects.all()

    def safely_get_queryset(self, queryset: QuerySet) -> QuerySet:
        return queryset.select_related("created_by").order_by("-created_at")

    @extend_schema(
        description="Roll a project secret API key", request=None, responses={200: ProjectSecretAPIKeySerializer}
    )
    @action(methods=["POST"], detail=True, url_path="roll")
    def roll(self, request: Request, *args: Any, **kwargs: Any) -> response.Response:
        instance = self.get_object()
        # Rolling hands back a usable secret, so it needs what granting the scopes needs.
        _enforce_caller_may_issue_key(request)
        _enforce_caller_may_grant_scopes(request, self, instance.scopes or [])
        serializer = cast(ProjectSecretAPIKeySerializer, self.get_serializer(instance))
        with transaction.atomic():
            serializer.roll(instance)
            _claim_session_reauth(request)
        return response.Response(serializer.data, status=status.HTTP_200_OK)
