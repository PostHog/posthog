import os
import re
import json
import time
import secrets
import urllib.parse
from base64 import b32encode
from binascii import unhexlify
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from typing import Any, NoReturn, Optional, cast

from django.conf import settings
from django.contrib.auth import login, update_session_auth_hash
from django.contrib.auth.password_validation import validate_password
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.db.models import Exists, OuterRef
from django.http import HttpRequest, HttpResponse, JsonResponse
from django.shortcuts import redirect, render
from django.utils import timezone as django_timezone
from django.utils.cache import patch_cache_control
from django.utils.html import escape
from django.views.decorators.http import require_http_methods

import jwt
import pydantic
import requests
import structlog
import posthoganalytics
from django_filters.rest_framework import DjangoFilterBackend
from django_otp import login as otp_login
from django_otp.plugins.otp_static.models import StaticDevice, StaticToken
from django_otp.plugins.otp_totp.models import TOTPDevice
from django_otp.util import random_hex
from drf_spectacular.utils import OpenApiResponse, extend_schema, extend_schema_field, extend_schema_view
from loginas.utils import is_impersonated_session
from opentelemetry import trace
from prometheus_client import Counter
from rest_framework import exceptions, mixins, serializers, status, viewsets
from rest_framework.exceptions import NotFound
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.views import APIView
from two_factor.forms import TOTPDeviceForm
from two_factor.utils import default_device

from posthog.schema import SessionReplayListConfiguration, UserUIConfiguration

from posthog.after_response import run_after_response
from posthog.api.email_verification import email_verification_code_verifier
from posthog.api.notification_settings import validate_notification_settings
from posthog.api.oauth.toolbar_service import (
    ToolbarOAuthError,
    ToolbarOAuthState,
    ToolbarOAuthStateReplayError,
    build_authorization_url,
    build_toolbar_oauth_state,
    get_or_create_toolbar_oauth_application,
    new_state_nonce,
    normalize_and_validate_app_url,
    refresh_tokens,
    validate_and_consume_toolbar_oauth_state,
)
from posthog.api.oauth.toolbar_views import redirect_to_toolbar_oauth_error
from posthog.api.organization import OrganizationSerializer
from posthog.api.services.flags_service import get_flags_from_service
from posthog.api.shared import OrganizationBasicSerializer, OrganizationNotificationLockSerializer, TeamBasicSerializer
from posthog.api.user_settings_viewset import CurrentUserLookupMixin
from posthog.api.utils import (
    ClassicBehaviorBooleanFieldSerializer,
    action,
    canonicalize_encoded_url,
    strip_url_userinfo,
    unparsed_hostname_in_allowed_url_list,
)
from posthog.auth import (
    IDJagAccessTokenAuthentication,
    OAuthAccessTokenAuthentication,
    PersonalAPIKeyAuthentication,
    SessionAuthentication,
    session_auth_required,
)
from posthog.cloud_utils import is_cloud
from posthog.constants import INVITE_DAYS_VALIDITY, PERMITTED_FORUM_DOMAINS, AvailableFeature
from posthog.email import is_email_available
from posthog.event_usage import (
    groups,
    report_user_deleted_account,
    report_user_email_change_requested,
    report_user_identity_change_refused,
    report_user_logged_in,
    report_user_updated,
    report_user_verified_email,
)
from posthog.exceptions_capture import capture_exception
from posthog.helpers.email_utils import (
    EmailLookupHandler,
    EmailNormalizer,
    EmailValidationHelper,
    reject_lookalike_email_characters,
    reject_plus_addressed_email,
    validate_display_name,
)
from posthog.helpers.impersonation import is_impersonated
from posthog.helpers.session_cache import SessionCache
from posthog.helpers.two_factor_session import (
    has_passkeys,
    normalize_verification_code,
    set_two_factor_verified_in_session,
)
from posthog.helpers.user_email_change import UserEmailChange
from posthog.helpers.verified_domain_enforcement import VERIFIED_DOMAIN_REQUIRED_ERROR, resolve_login_organization
from posthog.ip_restrictions import get_ip_blocked_organization_ids
from posthog.middleware import (
    IMPERSONATION_REASON_SESSION_KEY,
    get_impersonated_session_expires_at,
    is_read_only_impersonation,
)
from posthog.models import OrganizationInvite, Team, User, UserScenePersonalisation
from posthog.models.oauth import OAuthGrant, find_oauth_refresh_token, has_live_third_party_oauth_access
from posthog.models.onboarding_delegation import cancel_pending_delegation, clear_delegation_state
from posthog.models.organization import Organization, OrganizationMembership
from posthog.models.organization_domain import OrganizationDomain
from posthog.models.organization_integration import OrganizationIntegration
from posthog.models.organization_notification_lock import notification_locks_for_users
from posthog.models.organization_provisioning import OrganizationProvisioning
from posthog.models.personal_api_key import PersonalAPIKey, max_personal_api_keys_for_user
from posthog.models.team.team_provisioning_config import TeamProvisioningConfig
from posthog.models.user import ROLE_CHOICES, Notifications, OnboardingSkippedReason, ShortcutPosition, UserType
from posthog.models.webauthn_credential import WebauthnCredential
from posthog.permissions import (
    APIScopePermission,
    TimeSensitiveActionPermission,
    UserNoOrgMembershipDeletePermission,
    credential_admits_organization,
    credential_admits_team,
    get_authenticator_scoped_team_ids,
    get_request_reachable_organization_ids,
    organization_refuses_human_member_api_key,
)
from posthog.rate_limit import (
    OnboardingSkipThrottle,
    ToolbarOAuthRefreshThrottle,
    UserAuthenticationThrottle,
    UserEmailVerificationThrottle,
    UserVerifyEmailThrottle,
    VerifyEmailIPThrottle,
)
from posthog.session.activity import (
    list_user_sessions,
    revoke_other_sessions,
    revoke_other_sessions_for_request,
    revoke_user_auth_session,
    session_public_id,
    sync_current_session_metadata,
)
from posthog.session.models import Session
from posthog.session.reauth import (
    fresh_reauth_expires_at,
    reauth_is_fresh,
    sensitive_action_reference,
    step_up_required,
)
from posthog.tasks.email import (
    send_email_change_emails,
    send_password_changed_email,
    send_two_factor_auth_disabled_email,
    send_two_factor_auth_enabled_email,
)
from posthog.user_permissions import UserPermissions
from posthog.utils import get_safe_cache, safe_cache_set

from products.authorization.backend.facade import api as authorization
from products.authorization.backend.facade.contracts import Resource, Subject
from products.authorization.backend.facade.enums import Action, ResourceType
from products.dashboards.backend.facade.api import find_dashboard_team_id
from products.notifications.backend.facade.api import NotificationType
from products.workflows.backend.facade import api as workflows_api

REDIRECT_TO_SITE_COUNTER = Counter("posthog_redirect_to_site", "Redirect to site")
REDIRECT_TO_SITE_FAILED_COUNTER = Counter("posthog_redirect_to_site_failed", "Redirect to site failed")

NUM_2FA_BACKUP_CODES = 10

# `product_intro_seen` is exempt from the re-auth gate, so it gets a ceiling of its own. Only a new key
# is refused at the ceiling, so an intro the user already dismissed still reopens and closes.
MAX_PRODUCT_INTROS_SEEN = 100

# Building the person properties runs several queries. The user's own edits refresh them through
# "user updated", so the per-request refresh only catches slower drift such as project counts.
PERSON_PROPERTIES_REFRESH_INTERVAL_SECONDS = 60 * 60


logger = structlog.get_logger(__name__)
tracer = trace.get_tracer(__name__)


class ScenePersonalisationBasicSerializer(serializers.ModelSerializer):
    class Meta:
        model = UserScenePersonalisation
        fields = ["scene", "dashboard"]


class PendingInviteSerializer(serializers.Serializer):
    """Shape of each item in UserSerializer.pending_invites."""

    id = serializers.CharField()
    target_email = serializers.EmailField()
    organization_id = serializers.CharField()
    organization_name = serializers.CharField()
    created_at = serializers.DateTimeField()


class VerifyEmailRequestSerializer(serializers.Serializer):
    """Request body for POST /api/users/verify_email/."""

    # A string, not a UUIDField: an unknown uuid must answer the same way as a wrong code rather
    # than as a shape error.
    uuid = serializers.CharField(help_text="UUID of the user whose email is being verified.")
    code = serializers.CharField(
        help_text="The 6-digit verification code from the email. Whitespace, invisible characters, "
        "and grouping hyphens are removed and compatibility digits are folded to ASCII before checking.",
    )

    def validate_code(self, value: str) -> str:
        # Same rule as the login code: exactly 6 digits after normalization, so malformed input is
        # rejected here and never reaches the attempt budget.
        cleaned = normalize_verification_code(value)
        if not re.fullmatch(r"\d{6}", cleaned):
            raise serializers.ValidationError("Enter the 6-digit code from your email.")
        return cleaned


class OnboardingSkipRequestSerializer(serializers.Serializer):
    """Request body for POST /api/users/{id}/onboarding/skip/.

    Source of truth for OpenAPI / generated TS / zod / MCP — bind this serializer at
    runtime so the contract clients believe is enforced (length cap, choice validation,
    no extra fields) is actually enforced server-side.
    """

    reason = serializers.ChoiceField(
        choices=[("later", "Later"), ("other", "Other")],
        required=True,
        help_text=(
            "Why the user is leaving onboarding. 'later' keeps them able to return; "
            "'other' is a catch-all. 'delegated' is rejected here — use the delegate "
            "endpoint so the delegation invite is created atomically."
        ),
    )
    step_at_skip = serializers.CharField(
        required=False,
        allow_blank=True,
        max_length=64,
        help_text="Onboarding step key the user was on when skipping, for analytics only.",
    )


def _reserve_person_properties_refresh_if_due(user: User) -> bool:
    # Store the last refreshed project, not one key per project. A project switch through
    # AutoProjectMiddleware sends no "user updated", so a switch back to an earlier project
    # must refresh too.
    key = f"user_person_properties_refreshed:{user.id}"
    context = f"{user.current_organization_id}:{user.current_team_id}"
    if get_safe_cache(key) == context:
        return False
    safe_cache_set(key, context, timeout=PERSON_PROPERTIES_REFRESH_INTERVAL_SECONDS)
    return True


@tracer.start_as_current_span("user_serializer.identify")
def _refresh_person_properties(user: User) -> None:
    posthoganalytics.capture(
        distinct_id=user.distinct_id,
        event="update user properties",
        properties={"$set": user.get_analytics_metadata()},
    )


class UserSerializer(serializers.ModelSerializer):
    type = serializers.ChoiceField(
        choices=UserType.choices, read_only=True, help_text="Whether this user is a human or a service account."
    )
    has_password = serializers.SerializerMethodField()
    is_impersonated = serializers.SerializerMethodField()
    is_impersonated_until = serializers.SerializerMethodField()
    is_impersonated_read_only = serializers.SerializerMethodField()
    is_impersonated_reason = serializers.SerializerMethodField(
        help_text="The reason the operator gave when the current impersonation session started (or was last up/downgraded). Null when not impersonating."
    )
    sensitive_session_expires_at = serializers.SerializerMethodField()
    fresh_reauth_expires_at = serializers.SerializerMethodField(
        help_text=(
            "When the last re-authentication stops counting as fresh. Changing `email` after this needs a new "
            "re-authentication. Null when the session has none on record."
        )
    )
    is_2fa_enabled = serializers.SerializerMethodField()
    has_social_auth = serializers.SerializerMethodField()
    has_sso_enforcement = serializers.SerializerMethodField()
    pending_invites = serializers.SerializerMethodField()
    team = TeamBasicSerializer(read_only=True)
    organization = OrganizationSerializer(read_only=True)
    organizations = OrganizationBasicSerializer(many=True, read_only=True)
    set_current_organization = serializers.CharField(write_only=True, required=False)
    set_current_team = serializers.CharField(write_only=True, required=False)
    current_password = serializers.CharField(
        write_only=True,
        required=False,
        help_text=(
            "The user's current password. Required when changing `password` if the user already has a usable password set."
        ),
    )
    notification_settings = serializers.DictField(
        required=False,
        help_text=(
            "Map of notification preferences. Keys include `plugin_disabled`, `all_weekly_report_disabled`, "
            "`project_weekly_digest_disabled`, `error_tracking_weekly_digest_project_enabled`, "
            "`web_analytics_weekly_digest_project_enabled`, `organization_member_join_email_disabled`, "
            "`data_pipeline_error_threshold` (number between 0.0 and 1.0), and other per-topic switches. "
            "Values are either booleans, or (for per-project/per-resource keys) a map of IDs to booleans. "
            "Only the keys you send are updated — other preferences stay as-is."
        ),
    )
    scene_personalisation = ScenePersonalisationBasicSerializer(many=True, read_only=True)
    ui_configuration = serializers.JSONField(
        required=False,
        allow_null=True,
        help_text=(
            "Per-user UI customization, validated against the `UserUIConfiguration` schema. Covers SQL "
            "editor settings such as Vim mode and the vimrc. Send the complete object: it replaces the "
            "stored value wholesale. Null means no customization."
        ),
    )
    anonymize_data = ClassicBehaviorBooleanFieldSerializer(
        help_text="Whether PostHog should anonymize events captured for this user when identified."
    )
    role_at_organization = serializers.ChoiceField(choices=ROLE_CHOICES, required=False)
    # Intentionally NOT declared explicitly — Meta.read_only_fields below is silently ignored
    # for explicitly declared fields (a well-known DRF gotcha that drf-spectacular replicates
    # in its generated OpenAPI), so any explicit declaration here would re-open the writable
    # PATCH bypass on /api/users/@me/. Letting DRF auto-generate the field from the model
    # picks up the choices on User.onboarding_skipped_reason and Meta.read_only_fields wins.
    onboarding_delegated_to_organization_id = serializers.UUIDField(
        read_only=True,
        allow_null=True,
        help_text="Organization ID of the pending delegation invite, if any. Used by the frontend "
        "to scope the 'waiting for teammate' UI to the org where delegation was initiated.",
    )
    is_organization_first_user = serializers.SerializerMethodField()
    active_realtime_notification_types = serializers.SerializerMethodField(
        help_text=(
            "Real-time notification types that currently have a live dispatch site. "
            "Drives the in-app notifications settings UI. Read-only."
        ),
    )
    requires_credential_review = serializers.SerializerMethodField(
        help_text=(
            "True if the user belongs to an organization that a partner provisioned, has not yet "
            "acknowledged the access on their account, and has at least one Personal API Key or passkey, "
            "or a third-party OAuth application that can currently act as them. Used to gate a one-shot "
            "review screen on first post-provisioning login. Becomes False "
            "once the user POSTs to `/api/users/@me/credentials_review_complete/`. Read-only."
        ),
    )
    notification_locks = serializers.SerializerMethodField(
        help_text=(
            "Notification settings an organization admin enforces on this user. The matching "
            "controls are read-only, and `notification_settings` still holds the user's own "
            "choice underneath. Read-only."
        ),
    )
    personal_api_keys_limit = serializers.SerializerMethodField(
        help_text=(
            "How many personal API keys the user may hold, from the `personal_api_keys` billing "
            "entitlement of the user's organizations. The highest limit across their organizations "
            "applies, and 10 when no organization grants a limit. Creating a key beyond it is "
            "rejected with a validation error. Read-only."
        ),
    )

    class Meta:
        model = User
        fields = [
            "date_joined",
            "uuid",
            "distinct_id",
            "type",
            "first_name",
            "last_name",
            "email",
            "pending_email",
            "is_email_verified",
            "notification_settings",
            "notification_locks",
            "anonymize_data",
            "allow_impersonation",
            "toolbar_mode",
            "has_password",
            "id",
            "is_staff",
            "is_impersonated",
            "is_impersonated_until",
            "is_impersonated_read_only",
            "is_impersonated_reason",
            "sensitive_session_expires_at",
            "fresh_reauth_expires_at",
            "team",
            "organization",
            "organizations",
            "set_current_organization",
            "set_current_team",
            "password",
            "current_password",  # used when changing current password
            "events_column_config",
            "is_2fa_enabled",
            "has_social_auth",
            "has_sso_enforcement",
            "has_seen_product_intro_for",
            "scene_personalisation",
            "theme_mode",
            "hedgehog_config",
            "allow_sidebar_suggestions",
            "shortcut_position",
            "role_at_organization",
            "passkeys_enabled_for_2fa",
            "hide_mcp_hints",
            "ui_configuration",
            "onboarding_skipped_at",
            "onboarding_skipped_reason",
            "onboarding_skipped_organization_id",
            "onboarding_delegated_to_invite",
            "onboarding_delegated_to_organization_id",
            "onboarding_delegation_accepted_at",
            "is_organization_first_user",
            "active_realtime_notification_types",
            "pending_invites",
            "requires_credential_review",
            "notification_locks",
            "personal_api_keys_limit",
        ]

        read_only_fields = [
            "date_joined",
            "uuid",
            "distinct_id",
            "pending_email",
            "is_email_verified",
            "has_password",
            "id",
            "is_impersonated",
            "is_impersonated_until",
            "is_impersonated_read_only",
            "is_impersonated_reason",
            "sensitive_session_expires_at",
            "fresh_reauth_expires_at",
            "team",
            "organization",
            "organizations",
            "has_social_auth",
            "has_sso_enforcement",
            "onboarding_skipped_at",
            "onboarding_skipped_reason",
            "onboarding_skipped_organization_id",
            "onboarding_delegated_to_invite",
            "onboarding_delegated_to_organization_id",
            "onboarding_delegation_accepted_at",
            "is_organization_first_user",
            "active_realtime_notification_types",
            "pending_invites",
            "requires_credential_review",
        ]

        extra_kwargs = {
            "password": {"write_only": True},
        }

    def validate_first_name(self, value: str) -> str:
        return validate_display_name(value)

    def validate_last_name(self, value: str) -> str:
        return validate_display_name(value)

    def validate_email(self, value: str) -> str:
        normalized = EmailNormalizer.normalize(value)
        if self.instance and normalized == EmailNormalizer.normalize(self.instance.email):
            # Unchanged — don't re-validate a legacy '+' address on an unrelated profile edit. The
            # stored string is returned as it is, because an edit of the case alone reaches no
            # verification and so cannot rewrite the address a person signs in with.
            return self.instance.email
        reject_plus_addressed_email(value)
        reject_lookalike_email_characters(value)
        # Excluding the editor lets a legacy '+' account holder drop their own alias.
        exclude_user_id = self.instance.pk if self.instance else None
        if EmailValidationHelper.user_exists_with_stripped_alias(
            value, exclude_user_id=exclude_user_id
        ) or EmailValidationHelper.user_exists_with_gmail_canonical(value, exclude_user_id=exclude_user_id):
            raise serializers.ValidationError("There is already an account with this email address.", code="unique")
        # The alias check above reads active accounts, so a deactivated holder of the same folded
        # address passes it. Resolve on the fold every lookup shares, across every account.
        holders = EmailLookupHandler.users_matching_email(normalized, User.objects.all())
        if self.instance:
            holders = holders.exclude(pk=self.instance.pk)
        if holders.exists():
            raise serializers.ValidationError("There is already an account with this email address.", code="unique")
        return normalized

    def get_has_password(self, instance: User) -> bool:
        return bool(instance.password) and instance.has_usable_password()

    def get_is_impersonated(self, _) -> Optional[bool]:
        if "request" not in self.context:
            return None
        return is_impersonated_session(self.context["request"])

    def get_is_impersonated_until(self, _) -> Optional[str]:
        if "request" not in self.context or not is_impersonated_session(self.context["request"]):
            return None

        expires_at_time = get_impersonated_session_expires_at(self.context["request"])

        return expires_at_time.replace(tzinfo=UTC).isoformat() if expires_at_time else None

    def get_is_impersonated_read_only(self, _) -> Optional[bool]:
        if "request" not in self.context:
            return None
        if not is_impersonated_session(self.context["request"]):
            return None
        return is_read_only_impersonation(self.context["request"])

    def get_is_impersonated_reason(self, _) -> Optional[str]:
        if "request" not in self.context or not is_impersonated_session(self.context["request"]):
            return None
        return self.context["request"].session.get(IMPERSONATION_REASON_SESSION_KEY) or None

    def get_sensitive_session_expires_at(self, instance: User) -> Optional[str]:
        if "request" not in self.context:
            return None

        session = self.context["request"].session

        # A pending step-up means sensitive actions are blocked now regardless of age (see
        # TimeSensitiveActionPermission), so there is no fresh window to report.
        if step_up_required(session):
            return None

        reference = sensitive_action_reference(session)
        if reference is None:
            # This should always be covered by the middleware but just in case
            return None

        # Sensitive-action window expires at the most recent of session creation
        # or last step-up re-auth, plus the configured freshness age.
        session_expiry_time = datetime.fromtimestamp(reference) + timedelta(
            seconds=settings.SESSION_SENSITIVE_ACTIONS_AGE
        )

        return session_expiry_time.replace(tzinfo=UTC).isoformat()

    def get_fresh_reauth_expires_at(self, instance: User) -> Optional[str]:
        if "request" not in self.context:
            return None

        expires_at = fresh_reauth_expires_at(self.context["request"].session)
        if expires_at is None:
            return None

        return datetime.fromtimestamp(expires_at, tz=UTC).isoformat()

    @tracer.start_as_current_span("user_serializer.has_social_auth")
    def get_has_social_auth(self, instance: User) -> bool:
        return instance.social_auth.exists()

    @extend_schema_field(serializers.IntegerField())
    def get_personal_api_keys_limit(self, instance: User) -> int:
        return max_personal_api_keys_for_user(instance)

    @tracer.start_as_current_span("user_serializer.requires_credential_review")
    def get_requires_credential_review(self, instance: User) -> bool:
        if instance.credentials_reviewed_at is not None:
            return False
        # impersonating users shouldn't bounced into the credential review screen
        if is_impersonated(self.context.get("request")):
            return False
        # A self-signed-up user verifies their email before the first login, so nobody else can add
        # credentials to the account first. TeamProvisioningConfig and a Vercel installation cover
        # organizations provisioned before OrganizationProvisioning existed. A "connectable" Vercel
        # integration links an organization the user already owned, so it does not count.
        organization_id = OuterRef("organization_id")
        if (
            not OrganizationMembership.objects.filter(user=instance)
            .filter(
                Exists(OrganizationProvisioning.objects.filter(organization_id=organization_id))
                | Exists(TeamProvisioningConfig.objects.filter(team__organization_id=organization_id))
                | Exists(
                    OrganizationIntegration.objects.filter(
                        organization_id=organization_id,
                        kind=OrganizationIntegration.OrganizationIntegrationKind.VERCEL,
                    ).exclude(config__contains={"type": "connectable"})
                )
            )
            .exists()
        ):
            return False
        if PersonalAPIKey.objects.filter(user=instance).exists():
            return True
        if WebauthnCredential.objects.filter(user=instance).exists():
            return True
        # A provisioning partner's OAuth token is the access this screen exists to disclose, and it
        # is the one form of it that leaves no credential on the user's own record. Without this the
        # interstitial never fires for a partner that provisioned the account without also issuing a
        # personal API key, which is the default (see `issues_personal_api_key`).
        return has_live_third_party_oauth_access(instance)

    @tracer.start_as_current_span("user_serializer.is_2fa_enabled")
    def get_is_2fa_enabled(self, instance: User) -> bool:
        has_totp_device = default_device(instance) is not None
        has_passkey_2fa = bool(instance.passkeys_enabled_for_2fa) and has_passkeys(instance)
        return has_totp_device or has_passkey_2fa

    @tracer.start_as_current_span("user_serializer.has_sso_enforcement")
    def get_has_sso_enforcement(self, instance: User) -> bool:
        organization = instance.current_organization
        if not organization:
            return False

        return bool(
            OrganizationDomain.objects.get_sso_enforcement_for_email_address(instance.email, organization=organization)
        )

    def _is_self_request(self, instance: User) -> bool:
        # True when the requesting user is the same as the user being serialized.
        # Several SerializerMethodFields short-circuit when this is False so we don't
        # pay extra queries on staff retrievals or leak per-user data across users.
        request = self.context.get("request")
        return bool(request and request.user.id == instance.id)

    @tracer.start_as_current_span("user_serializer.is_organization_first_user")
    def get_is_organization_first_user(self, instance: User) -> bool | None:
        # Only compute when the serialized user is the requesting user. Avoids paying an
        # extra membership query on every /api/users/@me/ hit for admin/staff flows that
        # don't need this field, and ensures invitee attribution can't leak across users.
        if not self._is_self_request(instance):
            return None

        organization = instance.current_organization
        if organization is None:
            return None

        # "First user" == "didn't arrive via an invite". Direct signal (membership.invited_by IS NULL)
        # avoids the earliest-joined heuristic, which silently reassigns creator status if the
        # original creator leaves the org.
        membership = (
            OrganizationMembership.objects.filter(organization=organization, user=instance)
            .only("invited_by_id")
            .first()
        )
        if membership is None:
            return None
        return membership.invited_by_id is None

    @extend_schema_field({"type": "array", "items": {"type": "string"}})
    def get_active_realtime_notification_types(self, instance: User) -> list[str]:
        return [t.value for t in NotificationType]

    @staticmethod
    def _filter_active_realtime_notification_types(data: dict[str, object], shown_team: Team | None) -> None:
        raw_types = data.get("active_realtime_notification_types")
        if not isinstance(raw_types, list):
            return
        if shown_team is None or not workflows_api.messaging_failure_notices_enabled(
            shown_team, only_evaluate_locally=True
        ):
            data["active_realtime_notification_types"] = [
                notification_type
                for notification_type in raw_types
                if notification_type != NotificationType.MESSAGING_WORKFLOW_FAILING.value
            ]

    @extend_schema_field(OrganizationNotificationLockSerializer(many=True))
    def get_notification_locks(self, instance: User) -> list[dict]:
        """Every rule that reaches this person, across all the organizations they belong to."""
        if not self._is_self_request(instance):
            return []
        locks = notification_locks_for_users([instance.id]).get(instance.id, {})
        return [
            {"setting": governed.setting, "scope_id": governed.scope_id, "locked_value": value}
            for governed, value in sorted(locks.items(), key=lambda item: (item[0].setting, item[0].scope_id))
        ]

    @extend_schema_field(PendingInviteSerializer(many=True))
    @tracer.start_as_current_span("user_serializer.pending_invites")
    def get_pending_invites(self, instance: User) -> list[dict]:
        """Non-expired organization invites matching the user's email for orgs they aren't already in.

        Only returned when the serialized user is the requesting user — staff retrieving
        another account should not see that user's private invites.
        """
        if not self._is_self_request(instance) or not instance.email:
            return []

        normalized_email = EmailNormalizer.normalize(instance.email)
        existing_org_ids = OrganizationMembership.objects.filter(user=instance).values_list(
            "organization_id", flat=True
        )

        # Hard cap on the number of invites returned. /api/users/@me/ runs on every page
        # navigation; an outlier user invited to many orgs (e.g. a popular gmail.com address)
        # would otherwise ship a huge payload on every hit.
        PENDING_INVITES_MAX = 25

        invites = OrganizationInvite.objects.filter(
            target_email__iexact=normalized_email,
            created_at__gt=django_timezone.now() - timedelta(days=INVITE_DAYS_VALIDITY),
        ).exclude(organization_id__in=existing_org_ids)
        reachable_organizations = get_request_reachable_organization_ids(self.context.get("request"))
        if reachable_organizations is not None:
            invites = invites.filter(organization_id__in=reachable_organizations)
        invites = invites.select_related("organization").order_by("-created_at")[:PENDING_INVITES_MAX]

        return [
            {
                "id": str(invite.id),
                "target_email": invite.target_email,
                "organization_id": str(invite.organization_id),
                "organization_name": invite.organization.name,
                "created_at": invite.created_at,
            }
            for invite in invites
        ]

    def validate_set_current_organization(self, value: str) -> Organization:
        try:
            organization = Organization.objects.get(id=value)
            request = self.context["request"]
            if (
                credential_admits_organization(request, organization.id)
                and organization.memberships.filter(user=request.user).exists()
            ):
                # A member the org no longer admits can't point their session back at it — this
                # endpoint is on the enforcement whitelist, so it must refuse on its own.
                if OrganizationDomain.objects.is_user_blocked_by_domain_enforcement(
                    self.context["request"].user, organization
                ):
                    raise serializers.ValidationError(VERIFIED_DOMAIN_REQUIRED_ERROR, code="verified_domain_required")
                return organization
        except Organization.DoesNotExist:
            pass

        raise serializers.ValidationError(f"Object with id={value} does not exist.", code="does_not_exist")

    def validate_set_current_team(self, value: str) -> Team:
        try:
            team = Team.objects.get(pk=value)
            request = self.context["request"]
            if (
                credential_admits_team(request, team.id, team.organization_id)
                and request.user.teams.filter(pk=team.pk).exists()
            ):
                return team
        except Team.DoesNotExist:
            pass

        raise serializers.ValidationError(f"Object with id={value} does not exist.", code="does_not_exist")

    def validate_notification_settings(self, notification_settings: Notifications) -> Notifications:
        return validate_notification_settings(
            cast(User, self.instance), notification_settings, self.context.get("request")
        )

    def validate_ui_configuration(self, value: Optional[dict[str, Any]]) -> Optional[dict[str, Any]]:
        if value is None:
            return None
        try:
            UserUIConfiguration.model_validate(value)
            # The check above coerces "false" to a boolean, but the raw JSON is what gets stored.
            if value.get("session_replay") is not None:
                SessionReplayListConfiguration.model_validate(value["session_replay"], strict=True)
        except pydantic.ValidationError as e:
            errors = "; ".join(
                f"{'.'.join(str(part) for part in error['loc']) or 'root'}: {error['msg']}" for error in e.errors()
            )
            raise serializers.ValidationError(
                f"Does not match the UserUIConfiguration schema: {errors}", code="invalid_input"
            )
        return value

    def validate_password_change(
        self, instance: User, current_password: Optional[str], password: Optional[str]
    ) -> Optional[str]:
        if password:
            if instance.password and instance.has_usable_password():
                # If user has a password set, we check it's provided to allow updating it. We need to check that is both
                # usable (properly hashed) and that a password actually exists.
                if not current_password:
                    raise serializers.ValidationError(
                        {"current_password": ["This field is required when updating your password."]},
                        code="required",
                    )

                if not instance.check_password(current_password):
                    raise serializers.ValidationError(
                        {"current_password": ["Your current password is incorrect."]},
                        code="incorrect_password",
                    )
            try:
                validate_password(password, instance)
            except ValidationError as e:
                raise serializers.ValidationError({"password": e.messages})

        return password

    def validate_is_staff(self, value: bool) -> bool:
        if not self.context["request"].user.is_staff:
            raise exceptions.PermissionDenied("You are not a staff user, contact your instance admin.")
        return value

    def validate_role_at_organization(self, value):
        if value and value not in dict(ROLE_CHOICES):
            raise serializers.ValidationError("Invalid role selected")
        return value

    def validate_passkeys_enabled_for_2fa(self, value: bool) -> bool:
        """Validate that user has passkeys before enabling passkeys for 2FA"""
        from posthog.helpers.two_factor_session import has_passkeys

        if value:  # Only validate when enabling
            instance = cast(User, self.instance)
            if instance and not has_passkeys(instance):
                raise serializers.ValidationError(
                    "You must have at least one passkey set up before enabling passkeys for 2FA.",
                    code="no_passkeys",
                )
        return value

    def update(self, instance: "User", validated_data: Any) -> Any:
        # Update current_organization and current_team
        current_organization = validated_data.pop("set_current_organization", None)
        current_team = validated_data.pop("set_current_team", None)
        if current_organization:
            if current_team and not current_organization.teams.filter(pk=current_team.pk).exists():
                raise serializers.ValidationError(
                    {"set_current_team": ["Team must belong to the same organization in set_current_organization."]}
                )

            validated_data["current_organization"] = current_organization
            if not current_team:
                # Pick from the teams this user can access, as `validate_set_current_team` requires for an
                # explicit choice: project access control can hide the organization's first team.
                candidate_teams = instance.teams.filter(organization=current_organization)
                request = self.context.get("request")
                scoped_teams = get_authenticator_scoped_team_ids(getattr(request, "successful_authenticator", None))
                if scoped_teams:
                    candidate_teams = candidate_teams.filter(id__in=scoped_teams)
                current_team = candidate_teams.order_by("id").first()
                # Saving no team would let `User.team` later pick any accessible team, outside the
                # credential's team list, so refuse the switch instead.
                if current_team is None and scoped_teams:
                    raise serializers.ValidationError(
                        {"set_current_organization": [f"Object with id={current_organization.id} does not exist."]},
                        code="does_not_exist",
                    )
            validated_data["current_team"] = current_team
        elif current_team:
            validated_data["current_team"] = current_team
            validated_data["current_organization"] = current_team.organization

        # Fold both sides: `validate_email` hands back the stored address for an edit of the case
        # alone, and a legacy row can hold that address in any case.
        changes_email = "email" in validated_data and EmailNormalizer.normalize(
            validated_data["email"]
        ) != EmailNormalizer.normalize(instance.email)

        if changes_email and is_email_available():
            new_email = validated_data["email"]
            # Moving between two SSO-enforced domains of the same org is a domain migration, not an SSO bypass.
            # SSO enforcement can only be set on a verified domain, so an enforced domain is always verified.
            current_sso_enforced = OrganizationDomain.objects.get_sso_enforcement_for_email_address(instance.email)
            new_sso_enforced = OrganizationDomain.objects.get_sso_enforcement_for_email_address(new_email)
            current_domain = OrganizationDomain.objects.get_verified_for_email_address(instance.email)
            new_domain = OrganizationDomain.objects.get_verified_for_email_address(new_email)
            is_same_org_migration = (
                bool(current_sso_enforced)
                and bool(new_sso_enforced)
                and current_domain is not None
                and new_domain is not None
                and current_domain.organization_id == new_domain.organization_id
            )

            # Block bypass: a user on an SSO-enforced domain can't move off of it.
            if current_sso_enforced and not is_same_org_migration:
                raise serializers.ValidationError(
                    "You can't change your email because SSO is enforced on your current email's domain.",
                    code="sso_enforced_current_email",
                )
            # Block lockout: moving to an SSO-enforced domain blocks password reset and login.
            if new_sso_enforced and not is_same_org_migration:
                raise serializers.ValidationError(
                    "You can't change your email to a domain where SSO is enforced.",
                    code="sso_enforced_new_email",
                )
            validated_data.pop("email", None)  # staged as pending_email below, not written to `email` directly
            instance.pending_email = EmailNormalizer.normalize(new_email)
            instance.save(update_fields=["pending_email"])
            # The code is bound to the captured address, so a concurrent email change cannot
            # redirect this code: once a different address is staged, the code stops verifying.
            email_verification_code_verifier.send_code(instance, target_email=new_email)
            report_user_email_change_requested(cast(User, instance), verification_required=True)

        if validated_data.get("notification_settings"):
            validated_data["partial_notification_settings"] = validated_data.pop("notification_settings")

        # Update password
        current_password = validated_data.pop("current_password", None)
        password = self.validate_password_change(
            cast(User, instance), current_password, validated_data.pop("password", None)
        )

        old_passkeys_enabled_for_2fa = instance.passkeys_enabled_for_2fa
        updated_attrs = list(validated_data.keys())
        instance = cast(User, super().update(instance, validated_data))

        if password:
            # nosemgrep: python.django.security.audit.unvalidated-password.unvalidated-password (validated in validate_password_change above)
            instance.set_password(password)
            instance.save()
            update_session_auth_hash(self.context["request"], instance)
            updated_attrs.append("password")
            send_password_changed_email.delay(instance.id)

        # Only the upgrade (enabling) counts as a credential change — disabling is a downgrade and
        # deliberately does not revoke other sessions.
        credential_changed = bool(password) or (
            "passkeys_enabled_for_2fa" in validated_data
            and not old_passkeys_enabled_for_2fa
            and instance.passkeys_enabled_for_2fa
        )
        if credential_changed:
            # Revoke other sessions after update_session_auth_hash so the current (rotated) session is kept.
            revoke_other_sessions_for_request(self.context["request"], instance)

        if changes_email and "email" in validated_data:
            # Without email configured the new address lands on the account directly, so the change
            # completes here rather than at verification.
            report_user_email_change_requested(instance, verification_required=False)

        report_user_updated(instance, updated_attrs)

        return instance

    def to_representation(self, instance: Any) -> Any:
        # Refresh PostHog person properties so the dogfood instance keeps the user's
        # org/project/role properties current. posthoganalytics.capture is non-blocking
        # (the SDK ships events on a background thread) so this call doesn't add request
        # latency. Inline rather than via celery — the previous celery .delay() was a
        # synchronous broker round-trip that spiked to ~500ms+ in slow traces, which
        # was the whole reason for moving away from it. Server-side capture also keeps
        # working for clients running ad blockers, which a frontend-side identify would
        # silently miss.
        if _reserve_person_properties_refresh_if_due(instance):
            run_after_response(self.context.get("request"), lambda: _refresh_person_properties(instance))

        with tracer.start_as_current_span("user_serializer.default_fields"):
            data = super().to_representation(instance)

        request = self.context.get("request")
        if request is not None and data.get("team") is not None:
            if str(data["team"]["organization"]) in get_ip_blocked_organization_ids(request):
                data["team"] = None

        # `/api/users/@me/` has no tenant target, so `APIScopePermission` leaves a credential confined to
        # some organizations free to read the user's current project and organization in any other one.
        current_team_outside_reach = data.get("team") is not None and not credential_admits_team(
            request, data["team"]["id"], data["team"]["organization"]
        )
        if current_team_outside_reach:
            data["team"] = None
        if data.get("organization") is not None and not credential_admits_organization(
            request, data["organization"]["id"]
        ):
            data["organization"] = None
        # Clients such as the setup agent take `team` as the project to work in. A credential that reaches
        # one project names that project without doubt. With several, any pick could send a client's
        # writes to a project the user did not choose, so `team` stays null.
        shown_team: Team | None = instance.team if data.get("team") is not None else None
        if (
            current_team_outside_reach
            and request is not None
            and (sole_team := self._sole_reachable_team(instance, request)) is not None
        ):
            data["team"] = TeamBasicSerializer(sole_team, context=self.context).data
            data["organization"] = OrganizationSerializer(sole_team.organization, context=self.context).data
            shown_team = sole_team
        self._filter_active_realtime_notification_types(data, shown_team)
        scoped_teams = get_authenticator_scoped_team_ids(getattr(request, "successful_authenticator", None))
        if scoped_teams and (organization := data.get("organization")) is not None:
            organization["teams"] = [team for team in organization.get("teams") or [] if team["id"] in scoped_teams]
            scoped_projects = {team["project_id"] for team in organization["teams"]}
            organization["projects"] = [
                project for project in organization.get("projects") or [] if project["id"] in scoped_projects
            ]
        if data.get("organizations") is not None:
            data["organizations"] = [
                organization
                for organization in data["organizations"]
                if credential_admits_organization(request, organization["id"])
            ]

        # Backfill shortcut_position default for frontend if null
        with tracer.start_as_current_span("user_serializer.shortcut_position_backfill"):
            if data.get("shortcut_position") is None:
                data["shortcut_position"] = ShortcutPosition.ABOVE.value

        return data

    def _sole_reachable_team(self, user: User, request: Request) -> Team | None:
        reachable_organizations = get_request_reachable_organization_ids(request)
        if reachable_organizations is None:
            return None
        candidates = Team.objects.filter(organization_id__in=reachable_organizations)
        scoped_teams = get_authenticator_scoped_team_ids(getattr(request, "successful_authenticator", None))
        if scoped_teams:
            candidates = candidates.filter(id__in=scoped_teams)
        blocked_organizations = get_ip_blocked_organization_ids(request)
        if blocked_organizations:
            candidates = candidates.exclude(organization_id__in=blocked_organizations)

        user_permissions = self.context.get("user_permissions")
        if not isinstance(user_permissions, UserPermissions) or user_permissions.user != user:
            user_permissions = UserPermissions(user)
        # `/api/users/@me/` skips the organization gates that every route of the named project applies, so a
        # project those gates refuse must not be named here either.
        organization_admits: dict[str, bool] = {}
        sole_team: Team | None = None
        for team in candidates.select_related("organization").order_by("id"):
            organization_id = str(team.organization_id)
            if organization_id not in organization_admits:
                organization_admits[organization_id] = not (
                    OrganizationDomain.objects.is_user_blocked_by_domain_enforcement(user, team.organization)
                    or organization_refuses_human_member_api_key(request, team.organization)
                )
            if (
                not organization_admits[organization_id]
                or user_permissions.team(team).effective_membership_level is None
            ):
                continue
            if sole_team is not None:
                return None
            sole_team = team
        return sole_team


class ScenePersonalisationSerializer(serializers.ModelSerializer):
    dashboard = serializers.IntegerField(help_text="ID of the dashboard to show for the scene, in the current team.")

    class Meta:
        model = UserScenePersonalisation
        fields = ["scene", "dashboard"]
        read_only_fields = ["user", "team"]

    def validate_dashboard(self, value: int) -> int:
        instance = cast(User, self.instance)

        dashboard_team_id = find_dashboard_team_id(dashboard_id=value)
        if dashboard_team_id is None or instance.current_team is None or dashboard_team_id != instance.current_team.id:
            raise serializers.ValidationError("Dashboard must belong to the user's current team.")

        return value

    def validate(self, data):
        if "dashboard" not in data:
            raise serializers.ValidationError("Dashboard must be provided.")

        if "scene" not in data:
            raise serializers.ValidationError("Scene must be provided.")

        return data

    def save(self, **kwargs):
        instance = cast(User, self.instance)
        if not instance:
            # there must always be a user instance
            raise NotFound()

        validated_data = {**self.validated_data, **kwargs}

        return UserScenePersonalisation.objects.update_or_create(
            user=instance,
            team=instance.current_team,
            scene=validated_data["scene"],
            defaults={"dashboard_id": validated_data["dashboard"]},
        )


class ProductIntroSeenSerializer(serializers.Serializer):
    """Request body for PATCH /api/users/@me/product_intro_seen."""

    product_key = serializers.CharField(
        max_length=128,
        help_text=(
            "Which key in `has_seen_product_intro_for` to set. Any string is accepted: besides the "
            "product keys, the map holds keys composed per team and keys for surfaces that are not "
            "products."
        ),
    )
    seen = serializers.BooleanField(
        default=True,
        help_text="Whether the intro counts as seen. Send false to show it again.",
    )


class UserAuthSessionSerializer(serializers.ModelSerializer):
    """A cookie-auth login session shown on the user's 'Web sessions' screen."""

    id = serializers.SerializerMethodField(help_text="Identifier used to revoke this login session.")
    created_at = serializers.SerializerMethodField(
        help_text="When this login session was first created — the original sign-in time."
    )
    last_activity = serializers.DateTimeField(
        read_only=True, help_text="When this login session last made a request (refreshed periodically)."
    )
    location = serializers.CharField(
        read_only=True, help_text="Approximate city and country derived from the IP address, if known."
    )
    device = serializers.CharField(
        source="short_user_agent",
        read_only=True,
        help_text="Browser and operating system parsed from the user agent, e.g. 'Chrome 135 on macOS'.",
    )
    login_method = serializers.CharField(
        read_only=True, help_text="How this session signed in (e.g. password, Google, SAML)."
    )
    is_current = serializers.SerializerMethodField(
        help_text="Whether this is the login session making the current request."
    )

    class Meta:
        model = Session
        fields = ["id", "created_at", "last_activity", "location", "device", "login_method", "is_current"]

    @extend_schema_field({"type": "string", "format": "uuid"})
    def get_id(self, obj: Session) -> str:
        # Expose a stable, opaque id derived from the session key — never the key itself.
        return str(session_public_id(obj.session_key))

    @extend_schema_field({"type": "string", "format": "date-time", "nullable": True})
    def get_created_at(self, obj: Session) -> str | None:
        # The creation time lives in the encoded session payload, not a column.
        created = obj.get_decoded().get(settings.SESSION_COOKIE_CREATED_AT_KEY)
        if not created:
            return None
        return datetime.fromtimestamp(float(created), tz=UTC).isoformat()

    @extend_schema_field({"type": "boolean"})
    def get_is_current(self, obj: Session) -> bool:
        request = self.context.get("request")
        return bool(request and obj.session_key == request.session.session_key)


class RevokeOtherSessionsResponseSerializer(serializers.Serializer):
    revoked_count = serializers.IntegerField(help_text="Number of other login sessions that were revoked.")


class TwoFactorStatusSerializer(serializers.Serializer):
    is_enabled = serializers.BooleanField(help_text="Whether the user has any 2FA method enabled.")
    backup_codes_remaining = serializers.IntegerField(
        help_text="Number of unused backup codes. The codes themselves are only returned when they are generated."
    )
    method = serializers.CharField(
        allow_null=True, help_text='The primary 2FA method: "TOTP" or "passkey". Null when 2FA is off.'
    )
    has_passkeys = serializers.BooleanField(help_text="Whether the user has at least one verified passkey.")
    has_totp = serializers.BooleanField(help_text="Whether the user has an authenticator app set up.")
    passkeys_enabled_for_2fa = serializers.BooleanField(help_text="Whether passkeys count as a 2FA method.")


class UserGithubLoginSerializer(serializers.Serializer):
    github_login = serializers.CharField(
        allow_null=True,
        help_text="The user's resolved GitHub login, or null when no GitHub identity is linked.",
    )


def refuse_pending_email_promotion() -> NoReturn:
    """Refuse the change, because the address is no longer free.

    The staged address stays. Clearing it would leave a verified account with nothing staged, which
    is the state the replay shortcut in `verify_email` reads as a completed change, so the next
    request would report success for a change that never happened. Keeping it staged also keeps
    `cancel_email_change_request` available as the way out.
    """
    raise serializers.ValidationError(
        {"email": ["Another account now uses this email address. Start the change again with a different address."]},
        code="email_taken",
    )


@extend_schema(extensions={"x-product": "core"})
@extend_schema_view(
    retrieve=extend_schema(
        description=(
            "Retrieve a user's profile and settings. Pass `@me` as the UUID to fetch the authenticated user; "
            "non-staff callers may only access their own account."
        ),
    ),
    update=extend_schema(
        description=(
            "Replace the authenticated user's profile and settings. Pass `@me` as the UUID to update the authenticated "
            "user. Prefer the PATCH endpoint for partial updates — PUT requires every writable field to be provided."
        ),
    ),
    partial_update=extend_schema(
        description=("Update one or more of the authenticated user's profile fields or settings."),
    ),
)
class UserViewSet(
    CurrentUserLookupMixin,
    mixins.RetrieveModelMixin,
    mixins.UpdateModelMixin,
    mixins.ListModelMixin,
    mixins.DestroyModelMixin,
    viewsets.GenericViewSet,
):
    scope_object = "user"
    # None = derive scopes from scope_object per HTTP method; individual actions can override via @action(required_scopes=...)
    required_scopes: list[str] | None = None
    # Custom @action GETs that should map to user:read for OAuth / personal API keys
    scope_object_read_actions = ["list", "retrieve", "github_login"]
    throttle_classes = [UserAuthenticationThrottle]
    serializer_class = UserSerializer
    authentication_classes = [
        IDJagAccessTokenAuthentication,
        SessionAuthentication,
        OAuthAccessTokenAuthentication,
        PersonalAPIKeyAuthentication,
    ]
    permission_classes = [
        IsAuthenticated,
        APIScopePermission,
        UserNoOrgMembershipDeletePermission,
        TimeSensitiveActionPermission,
    ]
    time_sensitive_allow_if_only_fields = [
        "theme_mode",
        "set_current_organization",
        "set_current_team",
        "allow_sidebar_suggestions",
        "shortcut_position",
        "has_seen_product_intro_for",
        "events_column_config",
        "role_at_organization",
        "ui_configuration",
    ]
    time_sensitive_exclude_actions = [
        "hedgehog_config",
        "scene_personalisation",
        "product_intro_seen",
    ]
    # These actions only dismiss a screen (the credential review, the onboarding redirect). Requiring a
    # fresh session for them sends a user with an older session back to that screen on every load.
    time_sensitive_allow_actions = ["hedgehog_config", "credentials_review_complete", "onboarding_skip"]
    filter_backends = [DjangoFilterBackend]
    filterset_fields = ["is_staff", "email"]
    queryset = User.objects.filter(is_active=True).order_by("id")
    lookup_field = "uuid"

    def dangerously_get_required_scopes(self, request, view) -> list[str] | None:
        if self.action == "hedgehog_config":
            return ["user:read"] if request.method == "GET" else ["user:write"]
        return None

    def get_authenticators(self):
        if self.request and self.request.method == "DELETE":  # Do not support deleting own user account via the API
            return [SessionAuthentication()]

        return super().get_authenticators()

    def get_serializer_context(self):
        return {
            **super().get_serializer_context(),
            "user_permissions": UserPermissions(cast(User, self.request.user)),
        }

    def update(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        self.guard_identity_change(request)
        return super().update(request, *args, **kwargs)

    def guard_identity_change(self, request: Request) -> None:
        """Refuse an email or password change that the request cannot prove the account holder wants.

        This runs before serializer validation, because an email validation error would tell the
        caller which addresses already have an account.
        """
        # DRF types `request.data` as a mapping, but a JSON array or string body parses to a list or a
        # str. Such a body carries neither field, and the serializer rejects it with a 400.
        data = cast(Any, request.data)
        if not isinstance(data, Mapping):
            return

        email = data.get("email")
        changes_email = "email" in data and not (
            isinstance(email, str)
            and EmailNormalizer.normalize(email) == EmailNormalizer.normalize(self.get_object().email)
        )

        # The login email and the password decide who can sign in, so a leaked personal API key or
        # OAuth token must not reset either of them.
        if not isinstance(request.successful_authenticator, SessionAuthentication):
            if changes_email or "password" in data:
                report_user_identity_change_refused(
                    cast(User, request.user),
                    request=request,
                    field="email" if changes_email else "password",
                    reason="token_auth",
                )
                raise exceptions.PermissionDenied(
                    "You can only change your email or password from the PostHog app, not with an API key or token."
                )
            return

        # A session alone is not enough for the email, because the freshness window of
        # TimeSensitiveActionPermission is hours wide. The account holder re-authenticates first, which
        # for an account without a password means a passkey or an SSO round trip.
        if changes_email and not reauth_is_fresh(request.session):
            report_user_identity_change_refused(
                cast(User, request.user), request=request, field="email", reason="stale_reauth"
            )
            raise exceptions.PermissionDenied(
                "Confirm it's you before changing your email.",
                code="sensitive_action_required_reauth",
            )

    def perform_destroy(self, user: User) -> None:
        report_user_deleted_account(user)
        super().perform_destroy(user)

    @extend_schema(responses=UserGithubLoginSerializer)
    @action(methods=["GET"], detail=True, url_path="github_login")
    def github_login(self, request, **kwargs):
        user = self.get_object()
        return Response({"github_login": user.get_github_login()})

    @extend_schema(responses=UserAuthSessionSerializer(many=True))
    @action(
        methods=["GET"],
        detail=True,
        url_path="login_sessions",
        authentication_classes=[SessionAuthentication],
        permission_classes=[IsAuthenticated],
        pagination_class=None,
    )
    def login_sessions(self, request, **kwargs):
        """List the cookie-auth login sessions for the current user. Self-only — never another user."""
        user = cast(User, request.user)
        # Populate the current session's display metadata up front so it appears fully on first load
        # (the activity middleware otherwise only records it after this response is sent).
        sync_current_session_metadata(request, force=True)
        rows = list_user_sessions(user)
        current_key = request.session.session_key
        rows.sort(key=lambda row: row.session_key != current_key)  # current first, stable on -last_activity
        serializer = UserAuthSessionSerializer(rows, many=True, context=self.get_serializer_context())
        return Response(serializer.data)

    @extend_schema(request=None, responses={204: OpenApiResponse(description="Login session revoked.")})
    @action(
        methods=["DELETE"],
        detail=True,
        url_path=r"login_sessions/(?P<session_id>[0-9a-f-]+)",
        authentication_classes=[SessionAuthentication],
        permission_classes=[IsAuthenticated, TimeSensitiveActionPermission],
    )
    def revoke_login_session(self, request, session_id=None, **kwargs):
        """Revoke a single login session belonging to the current user. Self-only.

        Requires recent auth (TimeSensitiveActionPermission) so a stolen cookie can't weaponize
        revocation, and is blocked while impersonating via ImpersonationBlockedPathsMiddleware.
        """
        user = cast(User, request.user)
        if not revoke_user_auth_session(user, session_id):
            raise NotFound("Login session not found.")
        return Response(status=status.HTTP_204_NO_CONTENT)

    @extend_schema(request=None, responses=RevokeOtherSessionsResponseSerializer)
    @action(
        methods=["POST"],
        detail=True,
        url_path="login_sessions/revoke_others",
        authentication_classes=[SessionAuthentication],
        permission_classes=[IsAuthenticated, TimeSensitiveActionPermission],
    )
    def revoke_other_login_sessions(self, request, **kwargs):
        """Revoke every login session for the current user except the one making this request. Self-only.

        Requires recent auth (TimeSensitiveActionPermission) so a stolen cookie can't weaponize the
        "log out everywhere else" lock-out, and is blocked while impersonating.
        """
        user = cast(User, request.user)
        revoked_count = revoke_other_sessions(user, request.session.session_key)
        return Response({"revoked_count": revoked_count})

    @extend_schema(request=VerifyEmailRequestSerializer)
    @action(
        methods=["POST"],
        detail=False,
        permission_classes=[AllowAny],
        throttle_classes=[UserVerifyEmailThrottle, VerifyEmailIPThrottle],
    )
    def verify_email(self, request, **kwargs):
        body = VerifyEmailRequestSerializer(data=request.data if isinstance(request.data, dict) else {})
        body.is_valid(raise_exception=True)
        code = body.validated_data["code"]
        user_uuid = body.validated_data["uuid"]

        try:
            user: Optional[User] = User.objects.humans().filter(is_active=True).get(uuid=user_uuid)
        except (User.DoesNotExist, ValidationError):
            user = None

        # A replay of a spent code (double submit) is not a failure: the address is verified.
        # Do not create a session - no valid credential was presented.
        if user and user.is_email_verified is True and not user.pending_email:
            return Response({"success": True, "requires_login": True})

        if not user:
            raise serializers.ValidationError(
                {"code": ["This code is invalid or has expired."]},
                code="invalid_code",
            )
        attempts = email_verification_code_verifier.reserve_attempt(user)
        if email_verification_code_verifier.attempts_exceeded(attempts):
            # Refuse until the budget expires, but keep the code: anyone with the uuid can
            # reach this endpoint, and deleting the code here would let them block the user.
            raise serializers.ValidationError(
                {"code": ["Too many incorrect attempts. Try again later."]},
                code="too_many_attempts",
            )
        if not email_verification_code_verifier.check_code(user, code):
            raise serializers.ValidationError(
                {"code": ["This code is invalid or has expired."]},
                code="invalid_code",
            )
        email_verification_code_verifier.invalidate(user)

        # An unverified user's code proves the account address, not the staged one, so their
        # staged change stays pending until they verify it with a code sent to the new address.
        # A legacy account (is_email_verified None) counts as verified, like in the login flow
        # and in the verifier.
        if user.pending_email and user.is_email_verified is not False:
            old_email = user.email
            # `pending_email` holds whatever case the change was staged in.
            new_email = EmailNormalizer.normalize(user.pending_email)
            # Anyone can claim the address while the change waits for this code.
            change = UserEmailChange(user=user, new_email=new_email)
            if change.is_taken():
                refuse_pending_email_promotion()
            try:
                with transaction.atomic():
                    # ImpersonationBlockedPathsMiddleware refuses this request during impersonation, so this
                    # session belongs to the user and is the one that confirmed the code.
                    change.apply(keep_session_key=request.session.session_key)
            except IntegrityError:
                # A row that appeared since the check above reaches this write.
                user.refresh_from_db()
                refuse_pending_email_promotion()
            send_email_change_emails.delay(datetime.now(UTC).isoformat(), user.first_name, old_email, user.email)

        user.is_email_verified = True
        user.save()
        report_user_verified_email(user)

        user_has_passkeys = has_passkeys(user)
        passkeys_enabled_for_2fa = user_has_passkeys and user.passkeys_enabled_for_2fa
        if default_device(user) or passkeys_enabled_for_2fa:
            return Response({"success": True, "requires_2fa": True})

        # Don't hand a non-SSO session to an account whose domain enforces SSO — verifying an email
        # must not become a password-backend login path around the IdP. The user logs in via SSO.
        if OrganizationDomain.objects.get_sso_enforcement_for_email_address(user.email):
            return Response({"success": True, "requires_sso": True})

        # Domain enforcement: refuse blocked members — blocked admins still get a gated session.
        if not resolve_login_organization(user):
            return Response({"success": True, "requires_login": True})

        login(self.request, user, backend="django.contrib.auth.backends.ModelBackend")
        set_two_factor_verified_in_session(self.request)
        report_user_logged_in(user, request=self.request)
        return Response({"success": True})

    @action(
        methods=["POST"],
        detail=False,
        permission_classes=[AllowAny],
        throttle_classes=[UserEmailVerificationThrottle],
    )
    def request_email_verification(self, request, **kwargs):
        uuid = request.data.get("uuid") if isinstance(request.data, dict) else None
        if not is_email_available():
            raise serializers.ValidationError(
                "Cannot verify email address because email is not configured for your instance. Please contact your administrator.",
                code="email_not_available",
            )
        try:
            user = User.objects.filter(is_active=True).get(uuid=uuid)
        except (User.DoesNotExist, ValidationError):
            user = None
        if user:
            # Allow re-requests when there's a pending email change that still
            # needs to be verified, even though the current address is verified.
            if user.is_email_verified and not user.pending_email:
                raise serializers.ValidationError(
                    "Email is already verified.",
                    code="already_verified",
                )
            email_verification_code_verifier.send_code(user)

        return Response({"success": True})

    @action(
        methods=["PATCH"],
        detail=False,
    )
    def cancel_email_change_request(self, request, **kwargs):
        instance = request.user

        if not instance.pending_email:
            raise serializers.ValidationError(
                "No active email change requests found.",
                code="email_change_request_not_found",
            )

        instance.pending_email = None
        instance.save()
        # The target binding already rejects the code once pending_email clears. Delete the
        # state so no dead code or attempt counter waits out its TTL.
        email_verification_code_verifier.invalidate(instance)

        return Response(self.get_serializer(instance=instance).data)

    @extend_schema(
        request=OnboardingSkipRequestSerializer,
        responses=UserSerializer,
    )
    @action(methods=["POST"], detail=True, url_path="onboarding/skip", throttle_classes=[OnboardingSkipThrottle])
    def onboarding_skip(self, request, **kwargs):
        """
        Mark the current user as having exited onboarding with a non-delegated reason.
        Idempotent: the skip timestamp is only set on the first successful call.

        Callers wanting to delegate setup to a teammate must use the dedicated
        /organizations/{id}/invites/delegate/ endpoint, which atomically creates the
        invite and sets reason="delegated". This endpoint rejects that reason so state
        can't be faked without a real invite.
        """
        instance = self.get_object()

        # Bind the declared serializer at runtime so the contract clients believe is
        # enforced (length cap on step_at_skip, choice validation on reason, rejection
        # of malformed payloads) is actually enforced server-side.
        skip_serializer = OnboardingSkipRequestSerializer(data=request.data if isinstance(request.data, dict) else {})
        skip_serializer.is_valid(raise_exception=True)
        validated = skip_serializer.validated_data
        non_delegated_reasons = {OnboardingSkippedReason.LATER, OnboardingSkippedReason.OTHER}
        reason = validated["reason"]
        step_at_skip = validated.get("step_at_skip") or ""

        with transaction.atomic():
            locked = User.objects.select_for_update().get(pk=instance.pk)

            # If the user has a pending (not-yet-accepted) delegation, cancel it atomically.
            # Otherwise the delegate could still accept and silently become admin after the
            # delegator thinks they've backed out.
            pending_invite_id = (
                locked.onboarding_delegated_to_invite_id if locked.onboarding_delegation_accepted_at is None else None
            )
            if pending_invite_id is not None:
                # Per-instance delete() so ModelActivityMixin signals still fire.
                cancel_pending_delegation(locked_user=locked)
                # Re-read the user since post_delete may have cleared some fields already.
                locked.refresh_from_db()

            # Org-scoped skip: pin to the user's current org so this doesn't suppress
            # onboarding in other orgs they later join/create.
            current_org_id = getattr(locked, "current_organization_id", None) or (
                locked.organization.id if locked.organization else None
            )

            # Idempotency: preserve the first skip timestamp and short-circuit repeat analytics.
            already_skipped_non_delegated = bool(
                locked.onboarding_skipped_at and locked.onboarding_skipped_reason in non_delegated_reasons
            )
            update_fields = []
            if not already_skipped_non_delegated:
                locked.onboarding_skipped_at = datetime.now(UTC)
                update_fields.append("onboarding_skipped_at")
            if locked.onboarding_skipped_reason != reason:
                locked.onboarding_skipped_reason = reason
                update_fields.append("onboarding_skipped_reason")
            if locked.onboarding_skipped_organization_id != current_org_id:
                locked.onboarding_skipped_organization_id = current_org_id
                update_fields.append("onboarding_skipped_organization_id")
            # A stale FK to a delegation invite the delegate already accepted can remain; clear it
            # so the "waiting on teammate" UI doesn't re-engage.
            had_delegation_state = any(
                [
                    locked.onboarding_delegated_to_invite_id is not None,
                    locked.onboarding_delegated_to_organization_id is not None,
                    locked.onboarding_delegation_accepted_at is not None,
                ]
            )
            if had_delegation_state:
                clear_delegation_state(locked, save=False)
                update_fields.extend(
                    [
                        "onboarding_delegated_to_invite",
                        "onboarding_delegated_to_organization_id",
                        "onboarding_delegation_accepted_at",
                    ]
                )
            if update_fields:
                locked.save(update_fields=update_fields)

            # Sync the in-memory instance that will be serialized back to the caller.
            instance.refresh_from_db()

            if instance.distinct_id and not already_skipped_non_delegated:
                # Fire analytics only after the transaction commits, so a rolled-back
                # request doesn't produce a skip event the DB doesn't back.
                distinct_id = str(instance.distinct_id)
                analytics_groups = groups(instance.organization, instance.team)

                def _fire_skip_analytics() -> None:
                    try:
                        # Single event name with `reason` as a property keeps dashboards simple —
                        # counting skips doesn't require unioning event names.
                        posthoganalytics.capture(
                            distinct_id=distinct_id,
                            event="onboarding skipped",
                            properties={
                                "step_at_skip": step_at_skip or None,
                                "reason": reason,
                            },
                            groups=analytics_groups,
                        )
                    except Exception as exc:
                        capture_exception(exc)

                transaction.on_commit(_fire_skip_analytics)

        return Response(self.get_serializer(instance=instance).data)

    @action(methods=["POST"], detail=True)
    def scene_personalisation(self, request, **kwargs):
        instance = self.get_object()
        request_serializer = ScenePersonalisationSerializer(instance=instance, data=request.data, partial=True)
        request_serializer.is_valid(raise_exception=True)

        request_serializer.save()
        instance.refresh_from_db()

        return Response(self.get_serializer(instance=instance).data)

    @extend_schema(
        request=ProductIntroSeenSerializer,
        responses={
            200: OpenApiResponse(
                response={"type": "object", "additionalProperties": {"type": "boolean"}},
                description="The user's whole `has_seen_product_intro_for` map, after the merge.",
            )
        },
    )
    # `required_scopes` is explicit because the viewset resolves scopes from `scope_object` plus the
    # read/write action lists, and a custom @action is in neither — leaving it unset resolves to no
    # scopes at all, which `APIScopePermission` refuses outright, even for a wildcard token.
    @action(methods=["PATCH"], detail=True, required_scopes=["user:write"])
    def product_intro_seen(self, request, **kwargs) -> Response:
        """Record that this user has seen one product intro.

        Separate from the `has_seen_product_intro_for` field on the main user PATCH, which requires a
        recently authenticated session. Dismissing an intro must not depend on that: a re-auth prompt
        would cover the intro it interrupts, and the dismissal would never persist. Nothing reachable
        here changes an account, an organization, or a profile.

        Merging server-side also keeps two intros dismissed from separate tabs from dropping each
        other's key, which a read-modify-write of the whole map cannot avoid.
        """
        serializer = ProductIntroSeenSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        product_key = serializer.validated_data["product_key"]

        instance = self.get_object()

        with transaction.atomic():
            # Lock the user row so concurrent dismissals from separate tabs merge into the map instead of
            # overwriting it wholesale, and so the size cap counts committed keys rather than a stale read.
            locked = User.objects.select_for_update().get(pk=instance.pk)
            seen_for = locked.has_seen_product_intro_for or {}

            if product_key not in seen_for and len(seen_for) >= MAX_PRODUCT_INTROS_SEEN:
                raise serializers.ValidationError(
                    f"Cannot track more than {MAX_PRODUCT_INTROS_SEEN} product intros",
                    code="invalid_input",
                )

            locked.has_seen_product_intro_for = {**seen_for, product_key: serializer.validated_data["seen"]}
            locked.save(update_fields=["has_seen_product_intro_for"])

        return Response(locked.has_seen_product_intro_for)

    @action(
        methods=["GET", "PATCH"],
        detail=True,
        throttle_classes=[],
        authentication_classes=[
            IDJagAccessTokenAuthentication,
            SessionAuthentication,
            PersonalAPIKeyAuthentication,
            OAuthAccessTokenAuthentication,
        ],
    )
    def hedgehog_config(self, request, **kwargs):
        instance = self.get_object()
        if request.method == "GET":
            return Response(instance.hedgehog_config or {})
        else:
            instance.hedgehog_config = request.data
            instance.save()
            return Response(instance.hedgehog_config)

    # Deprecated - use two_factor_start_setup instead
    @action(methods=["GET"], detail=True)
    def start_2fa_setup(self, request, **kwargs):
        return self.two_factor_start_setup(request, **kwargs)

    @action(methods=["GET"], detail=True)
    def two_factor_start_setup(self, request, **kwargs):
        key = random_hex(20)
        rawkey = unhexlify(key.encode("ascii"))
        b32key = b32encode(rawkey).decode("utf-8")

        # Concurrent requests can overwrite session saves, breaking the 2FA setup flow, but cache is atomic
        session_cache = SessionCache(request.session)

        # Store for 10 minutes (same as django-two-factor-auth setup flow)
        session_cache.set("django_two_factor-hex", key, timeout=600, store_in_session=True)
        session_cache.set(
            "django_two_factor-qr_secret_key",
            b32key,
            timeout=600,
            store_in_session=True,
        )

        # Return the secret key so the frontend can generate QR code and show it for manual entry
        return Response(
            {
                "success": True,
                "secret": b32key,
            }
        )

    # Deprecated - use two_factor_validate instead
    @action(methods=["POST"], detail=True)
    def validate_2fa(self, request, **kwargs):
        return self.two_factor_validate(request, **kwargs)

    @action(methods=["POST"], detail=True)
    def two_factor_validate(self, request, **kwargs):
        session_cache = SessionCache(request.session)
        hex_key = session_cache.get("django_two_factor-hex")

        if not hex_key:
            raise serializers.ValidationError(
                "2FA setup session expired. Please start setup again.",
                code="setup_expired",
            )

        form = TOTPDeviceForm(
            hex_key,
            request.user,
            data={"token": request.data["token"]},
        )
        if not form.is_valid():
            raise serializers.ValidationError("Token is not valid", code="token_invalid")
        form.save()
        otp_login(request, default_device(request.user))
        set_two_factor_verified_in_session(request)

        send_two_factor_auth_enabled_email.delay(request.user.id)

        session_cache.delete("django_two_factor-hex")
        session_cache.delete("django_two_factor-qr_secret_key")

        revoke_other_sessions_for_request(request, cast(User, request.user))

        return Response({"success": True})

    @extend_schema(responses={200: TwoFactorStatusSerializer})
    @action(methods=["GET"], detail=True)
    def two_factor_status(self, request, **kwargs):
        """Get current 2FA status, including how many backup codes are left."""
        from posthog.helpers.two_factor_session import has_passkeys

        user = self.get_object()
        totp_device = TOTPDevice.objects.filter(user=user).first()
        static_device = StaticDevice.objects.filter(user=user).first()
        user_has_passkeys = has_passkeys(user)
        passkeys_enabled_for_2fa = user_has_passkeys and user.passkeys_enabled_for_2fa

        backup_codes_remaining = static_device.token_set.count() if static_device else 0

        # Determine 2FA method
        method = None
        if totp_device:
            method = "TOTP"
        elif passkeys_enabled_for_2fa:
            method = "passkey"

        return Response(
            {
                "is_enabled": default_device(user) is not None or passkeys_enabled_for_2fa,
                "backup_codes_remaining": backup_codes_remaining if totp_device else 0,
                "method": method,
                "has_passkeys": user_has_passkeys,
                "has_totp": totp_device is not None,
                "passkeys_enabled_for_2fa": passkeys_enabled_for_2fa,
            }
        )

    @action(methods=["POST"], detail=True)
    def two_factor_backup_codes(self, request, **kwargs):
        """Generate new backup codes, invalidating any existing ones"""
        user = self.get_object()

        # Ensure user has 2FA enabled
        if not default_device(user):
            raise serializers.ValidationError("2FA must be enabled first", code="2fa_not_enabled")

        # Remove existing backup codes
        static_device = StaticDevice.objects.filter(user=user).first()
        if static_device:
            static_device.token_set.all().delete()
        else:
            static_device = StaticDevice.objects.create(user=user, name="Backup Codes")

        # Generate new backup codes
        backup_codes = []
        for _ in range(NUM_2FA_BACKUP_CODES):
            token = StaticToken.random_token()
            static_device.token_set.create(token=token)
            backup_codes.append(token)

        return Response({"backup_codes": backup_codes})

    @action(methods=["POST"], detail=True)
    def two_factor_disable(self, request, **kwargs):
        """Disable 2FA and remove all related devices"""
        user = self.get_object()

        # Remove all 2FA devices
        TOTPDevice.objects.filter(user=user).delete()
        StaticDevice.objects.filter(user=user).delete()

        send_two_factor_auth_disabled_email.delay(user.id)

        return Response({"success": True})

    @extend_schema(
        request=None,
        responses={204: None},
        description=(
            "Mark the user as having reviewed their existing credentials. Idempotent. "
            "Flips `requires_credential_review` to False so the post-login interstitial "
            "isn't shown again. Does not modify any credentials; the user revokes "
            "individual Personal API Keys and passkeys via their existing endpoints from "
            "the same screen."
        ),
    )
    @action(
        methods=["POST"],
        detail=True,
        url_path="credentials_review_complete",
        authentication_classes=[SessionAuthentication],
    )
    def credentials_review_complete(self, request, **kwargs):
        # Session-only auth: this endpoint dismisses the partner-issued-credential
        # review screen, so accepting PersonalAPIKeyAuthentication here would let
        # the attacker who minted the PAK silently dismiss their own surfacing.
        user = self.get_object()
        if user.credentials_reviewed_at is None:
            user.credentials_reviewed_at = django_timezone.now()
            user.save(update_fields=["credentials_reviewed_at"])
        return Response(status=204)


###
# Toolbar


def _user_can_access_toolbar(user: User, team: Team) -> bool:
    """Whether the user is allowed to launch the toolbar for this team."""
    return authorization.check(
        resource=Resource(type=ResourceType.TOOLBAR, project_id=team.pk),
        action=Action.VIEW,
        subject=Subject(user_id=user.pk),
    )


TOOLBAR_OAUTH_PENDING_AUTHORIZE_SESSION_KEY = "toolbar_oauth_pending_authorize"
TOOLBAR_OAUTH_PENDING_AUTHORIZE_TTL_SECONDS = 10 * 60
# Bounds the session when the toolbar is opened many times without a confirmation.
TOOLBAR_OAUTH_PENDING_AUTHORIZE_MAX = 5


def _render_toolbar_oauth_authorize(request: HttpRequest, context: dict[str, Any]) -> HttpResponse:
    response = render(request, "toolbar_oauth_authorize.html", context)
    patch_cache_control(response, no_store=True)
    return response


def _live_pending_toolbar_authorizations(request: HttpRequest) -> dict[str, dict[str, Any]]:
    pending_by_nonce = request.session.get(TOOLBAR_OAUTH_PENDING_AUTHORIZE_SESSION_KEY)
    if not isinstance(pending_by_nonce, dict):
        return {}
    now = time.time()
    return {
        nonce: pending
        for nonce, pending in pending_by_nonce.items()
        if now - pending.get("created_at", 0) <= TOOLBAR_OAUTH_PENDING_AUTHORIZE_TTL_SECONDS
    }


@require_http_methods(["GET", "POST"])
def toolbar_oauth_authorize(request: HttpRequest) -> HttpResponse:
    """
    Start the toolbar OAuth flow.

    GET validates the redirect URL and the client-provided PKCE code_challenge, keeps them in the session under a
    one-time nonce bound to the current project, and shows a confirmation page. The OAuth authorization endpoint
    issues the code without a consent screen of its own, because the toolbar application is first party, so only
    the CSRF-protected POST from that page builds a signed state and starts OAuth. The client holds the
    code_verifier and exchanges the code for tokens itself.
    """
    # login_required in urls.py guarantees a signed-in user.
    user = cast(User, request.user)
    team = user.team
    if not team:
        return HttpResponse("No project found", status=400)

    if not _user_can_access_toolbar(user, team):
        return HttpResponse("You don't have access to the toolbar for this project.", status=403)

    if request.method == "POST":
        pending_by_nonce = _live_pending_toolbar_authorizations(request)
        pending = pending_by_nonce.pop(request.POST.get("nonce", ""), None)
        request.session[TOOLBAR_OAUTH_PENDING_AUTHORIZE_SESSION_KEY] = pending_by_nonce
        # The project can change in another tab between the page and the click, and the token must be for the
        # project the page was shown for.
        if not pending or pending["team_id"] != team.id:
            return redirect_to_toolbar_oauth_error(
                request,
                title="This toolbar sign-in expired",
                message="Open the toolbar from your site again to start a new sign-in.",
                status_code=400,
            )
        redirect_url = pending["app_url"]
        code_challenge = pending["code_challenge"]
    else:
        redirect_url = request.GET.get("redirect")
        if not redirect_url:
            return HttpResponse("You need to pass a url to ?redirect=", status=400)

        code_challenge = request.GET.get("code_challenge")
        if not code_challenge:
            return HttpResponse("You need to pass a ?code_challenge=", status=400)

    try:
        app_url = normalize_and_validate_app_url(team, redirect_url)

        if request.method == "GET":
            nonce = secrets.token_urlsafe(32)
            pending_by_nonce = _live_pending_toolbar_authorizations(request)
            pending_by_nonce[nonce] = {
                "app_url": app_url,
                "code_challenge": code_challenge,
                "team_id": team.id,
                "created_at": time.time(),
            }
            request.session[TOOLBAR_OAUTH_PENDING_AUTHORIZE_SESSION_KEY] = dict(
                list(pending_by_nonce.items())[-TOOLBAR_OAUTH_PENDING_AUTHORIZE_MAX:]
            )
            return _render_toolbar_oauth_authorize(
                request,
                {
                    "email": user.email,
                    "domain": urllib.parse.urlparse(app_url).hostname,
                    "redirect_url": app_url,
                    "project_name": team.name,
                    "nonce": nonce,
                },
            )

        oauth_app = get_or_create_toolbar_oauth_application(user=user)

        signed_state, _expires_at = build_toolbar_oauth_state(
            ToolbarOAuthState(
                nonce=new_state_nonce(),
                user_id=user.id,
                team_id=team.id,
                app_url=app_url,
            )
        )

        authorization_url = build_authorization_url(
            application=oauth_app, state=signed_state, code_challenge=code_challenge
        )
    except ToolbarOAuthError as exc:
        if exc.code == "forbidden_app_url":
            return redirect_to_toolbar_oauth_error(
                request,
                title="Domain not authorized",
                message="The toolbar cannot authenticate on this domain because it is not in your project's authorized URLs.",
                unauthorized_url=redirect_url,
                status_code=exc.status_code,
            )
        return HttpResponse(exc.detail, status=exc.status_code)

    # Chromium checks every redirect after a form submission against CSP form-action, and the last one goes to the
    # user's site. A meta refresh starts a new navigation, so the OAuth redirects are not part of the submission.
    return _render_toolbar_oauth_authorize(request, {"continue_url": authorization_url})


@require_http_methods(["GET", "HEAD"])
def toolbar_oauth_check(request):
    return HttpResponse("ok", status=200)


@require_http_methods(["GET"])
def toolbar_oauth_callback(request):
    """
    OAuth callback endpoint (redirect_uri for toolbar OAuth).

    Validates the signed state and redirects back to the customer's app_url
    with the authorization code in the URL fragment. The client holds the PKCE
    verifier and exchanges the code for tokens itself.
    """
    # Clean up legacy session keys from the old server-side PKCE flow
    request.session.pop("toolbar_oauth_code_verifier", None)
    request.session.pop("toolbar_oauth_code_verifier_ts", None)

    error = request.GET.get("error")
    if error:
        description = escape(request.GET.get("error_description", error))
        return HttpResponse(
            description, status=400, content_type="text/plain"
        )  # nosemgrep: reflected-data-httpresponse

    code = request.GET.get("code")
    state = request.GET.get("state")

    if not (code and state):
        return HttpResponse("Missing code or state", status=400)

    if not re.match(r"^[A-Za-z0-9._~-]+$", code):
        return HttpResponse("Invalid authorization code format", status=400)

    if not request.user.is_authenticated:
        return HttpResponse("Not authenticated", status=401)

    team = request.user.team
    if not team:
        return HttpResponse("No project found", status=400)

    if not _user_can_access_toolbar(request.user, team):
        return HttpResponse("You don't have access to the toolbar for this project.", status=403)

    try:
        state_payload = validate_and_consume_toolbar_oauth_state(
            signed_state=state,
            request_user=request.user,
            request_team=team,
            code=code,
        )
        oauth_app = get_or_create_toolbar_oauth_application(user=request.user)
    except ToolbarOAuthError as exc:
        # A refused state never sends the code to the toolbar, so remove the grant before anyone can redeem it. A
        # replay with the code that claimed the state is the exception: the first callback may have sent it already.
        if not isinstance(exc, ToolbarOAuthStateReplayError):
            OAuthGrant.objects.filter(
                code=code, user=request.user, application__name=settings.TOOLBAR_OAUTH_APPLICATION_NAME
            ).delete()
        if exc.code == "invalid_state":
            # The state lives a few minutes, and a sign-in prompt on the way can outlast it. Say how to start over.
            return redirect_to_toolbar_oauth_error(
                request,
                title="This toolbar sign-in expired",
                message="Open the toolbar from your site again to start a new sign-in.",
                status_code=exc.status_code,
            )
        return HttpResponse(exc.detail, status=exc.status_code)

    # The first-party auto-approval path issues this grant with an org-wide
    # scoped_teams=[] (unrestricted across every team in the org), since the generic
    # /oauth/authorize/ view has no notion of which team a toolbar launch was verified
    # for. Narrow it to the verified team here, before the client can exchange the code,
    # so the resulting tokens can't be replayed against a team where toolbar access is denied.
    OAuthGrant.objects.filter(code=code, application=oauth_app, user=request.user).update(scoped_teams=[team.id])

    # Re-validate app_url from the signed state against the team's allowlist.
    # validate_and_consume_toolbar_oauth_state already does this, but repeating
    # the call here makes the sanitisation visible at the point of use, which
    # satisfies static-analysis tools that trace the taint from request.GET.
    try:
        app_url = normalize_and_validate_app_url(team, state_payload["app_url"])
    except ToolbarOAuthError as exc:
        return HttpResponse(exc.detail, status=exc.status_code)

    parsed = urllib.parse.urlparse(app_url)
    original_fragment = parsed.fragment
    base_url = urllib.parse.urlunparse(parsed._replace(fragment=""))
    quoted_code = urllib.parse.quote(code, safe="")
    quoted_client_id = urllib.parse.quote(oauth_app.client_id, safe="")
    # The toolbar builds every API path from these ids. The grant above is scoped to this team, so they name the only
    # project its token can reach. Older toolbar builds read up to client_id and ignore the rest.
    toolbar_param = (
        f"__posthog_toolbar=code:{quoted_code},client_id:{quoted_client_id},"
        f"team_id:{team.id},project_id:{team.project_id}"
    )
    if original_fragment:
        # SPA hash routes (e.g. `#/login`) treat the entire post-`#` substring
        # as the path, so `&` would make the auth params part of the route and
        # 404. `?` is the standard hash-query separator that React Router,
        # Vue Router, etc. split on. If the fragment already has a `?` (e.g.
        # `#/login?foo=bar`), keep using `&` to extend the existing hash query.
        if original_fragment.startswith("/") and "?" not in original_fragment:
            separator = "?"
        else:
            separator = "&"
        fragment = f"{original_fragment}{separator}{toolbar_param}"
    else:
        fragment = toolbar_param
    return redirect(f"{base_url}#{fragment}")


class ToolbarOAuthRefreshView(APIView):
    """
    Refresh toolbar OAuth tokens.

    No session auth — the refresh_token itself is the credential.
    CSRF exempt via DRF's SessionAuthentication not being listed.
    """

    permission_classes = [AllowAny]
    authentication_classes = []
    throttle_classes = [ToolbarOAuthRefreshThrottle]

    def post(self, request):
        try:
            body = json.loads(request.body or "{}")
        except json.JSONDecodeError:
            return JsonResponse({"code": "invalid_json", "detail": "Request body must be valid JSON"}, status=400)

        refresh_token = body.get("refresh_token")
        client_id = body.get("client_id")
        if not refresh_token or not client_id:
            return JsonResponse(
                {"code": "invalid_request", "detail": "refresh_token and client_id are required"}, status=400
            )

        # Re-check current toolbar access here: the token itself is the only credential on this
        # AllowAny endpoint, so a user whose access was revoked after the token was issued must
        # not be able to keep minting fresh tokens with it. Check against the token's own scoped
        # team, not the user's current team - the user can switch their active team to one they
        # still have access to while continuing to refresh a token scoped to a different, revoked
        # project.
        token_record = find_oauth_refresh_token(refresh_token)
        if token_record:
            scoped_team_ids = token_record.scoped_teams or []
            team = Team.objects.filter(pk__in=scoped_team_ids).first() if len(scoped_team_ids) == 1 else None
            if not team or not _user_can_access_toolbar(token_record.user, team):
                logger.warning("toolbar_oauth_refresh_denied", reason="access_revoked")
                return JsonResponse(
                    {"code": "forbidden", "detail": "You don't have access to the toolbar for this project."},
                    status=403,
                )

        try:
            token_payload = refresh_tokens(client_id=client_id, refresh_token=refresh_token)
        except ToolbarOAuthError as exc:
            logger.warning("toolbar_oauth_refresh_failed", code=exc.code)
            return JsonResponse({"code": exc.code, "detail": exc.detail}, status=exc.status_code)

        logger.info("toolbar_oauth_refresh_success")
        return JsonResponse(
            {
                "access_token": token_payload["access_token"],
                "refresh_token": token_payload["refresh_token"],
                "expires_in": token_payload["expires_in"],
            }
        )


toolbar_oauth_refresh = ToolbarOAuthRefreshView.as_view()


@session_auth_required
def get_toolbar_preloaded_flags(request):
    """Retrieve cached feature flags for toolbar"""
    toolbar_flags_key = request.GET.get("key")

    if not toolbar_flags_key:
        logger.warning("[Toolbar Flags] No key parameter provided")
        return JsonResponse({"error": "key parameter is required"}, status=400)

    cache_key = f"toolbar_flags_{toolbar_flags_key}"
    cache_data = cache.get(cache_key)

    if cache_data is None:
        logger.warning(f"[Toolbar Flags] Flags not found or expired for key: {toolbar_flags_key}")
        return JsonResponse({"error": "Flags not found or expired"}, status=404)

    # Security: Verify the requesting user has access to this team's flags
    if cache_data.get("team_id") != request.user.team.id:
        logger.warning(
            f"[Toolbar Flags] User {request.user.id} attempted to access toolbar flags for team {cache_data.get('team_id')}"
        )
        return JsonResponse({"error": "Unauthorized"}, status=403)

    if not _user_can_access_toolbar(request.user, request.user.team):
        return JsonResponse({"error": "Unauthorized"}, status=403)

    feature_flags = cache_data.get("feature_flags", {})

    return JsonResponse({"featureFlags": feature_flags})


TOOLBAR_ENTITLEMENT_FEATURES: list[AvailableFeature] = [
    AvailableFeature.TOOLBAR_HEATMAPS,
]


def _toolbar_entitlements(organization: Organization) -> dict[str, bool]:
    """Gated toolbar tools are a Cloud plan entitlement, so every self-hosted deployment keeps them."""
    if not is_cloud():
        return {feature.value: True for feature in TOOLBAR_ENTITLEMENT_FEATURES}
    return {feature.value: organization.is_feature_available(feature) for feature in TOOLBAR_ENTITLEMENT_FEATURES}


class ToolbarEntitlementsSerializer(serializers.Serializer):
    entitlements = serializers.DictField(
        child=serializers.BooleanField(),
        help_text="Whether the current organization has each toolbar plan entitlement, keyed by feature name.",
    )


class ToolbarEntitlementsErrorSerializer(serializers.Serializer):
    error = serializers.CharField(help_text="Why toolbar entitlements could not be retrieved.")


class ToolbarEntitlementsView(APIView):
    authentication_classes = [SessionAuthentication]
    permission_classes = [IsAuthenticated]
    include_in_api_docs = True

    @extend_schema(
        extensions={"x-product": "core"},
        responses={
            200: ToolbarEntitlementsSerializer,
            400: ToolbarEntitlementsErrorSerializer,
            403: ToolbarEntitlementsErrorSerializer,
        },
    )
    def get(self, request: Request) -> JsonResponse:
        user = cast(User, request.user)
        team = user.team
        if not team:
            return JsonResponse({"error": "No team found"}, status=400)

        if not _user_can_access_toolbar(user, team):
            return JsonResponse({"error": "Unauthorized"}, status=403)

        return JsonResponse({"entitlements": _toolbar_entitlements(team.organization)})


get_toolbar_entitlements = session_auth_required(ToolbarEntitlementsView.as_view())


@session_auth_required
@require_http_methods(["POST"])
def prepare_toolbar_preloaded_flags(request):
    """
    Evaluate feature flags for a user and store them in cache for toolbar launch.
    Returns a cache key to avoid URL length limits.
    """
    try:
        data = json.loads(request.body)
        distinct_id = data.get("distinct_id")

        if not distinct_id:
            logger.warning("[Toolbar Flags] No distinct_id provided")
            return JsonResponse({"error": "distinct_id is required"}, status=400)

        team = request.user.team
        if not team:
            logger.warning("[Toolbar Flags] No team found")
            return JsonResponse({"error": "No team found"}, status=400)

        if not _user_can_access_toolbar(request.user, team):
            return JsonResponse({"error": "Unauthorized"}, status=403)

        # Use Rust flags service. Pass the internal token so this Django -> Rust
        # call bypasses the team's billing limiter and isn't counted as customer
        # SDK traffic — the toolbar launch is internal PostHog UI, not an SDK call.
        result = get_flags_from_service(
            token=team.api_token,
            distinct_id=distinct_id,
            groups={},
            internal_request_token=settings.INTERNAL_REQUEST_TOKEN,
        )
        flags = {
            flag_key: (
                flag_data.get("variant") if flag_data.get("variant") is not None else flag_data.get("enabled", False)
            )
            for flag_key, flag_data in result.get("flags", {}).items()
        }

        key = secrets.token_urlsafe(16)
        cache_key = f"toolbar_flags_{key}"
        cache_data = {
            "feature_flags": flags,
            "team_id": team.id,
        }

        cache.set(cache_key, cache_data, timeout=300)  # 5 minute TTL

        return JsonResponse({"key": key, "flag_count": len(flags)})
    except requests.RequestException as e:
        logger.exception("Flags service unavailable", error=str(e))
        return JsonResponse({"error": "Service temporarily unavailable"}, status=503)
    except (json.JSONDecodeError, ValueError, KeyError) as e:
        logger.exception("Error preparing toolbar launch", error=str(e))
        return JsonResponse({"error": "Invalid request"}, status=400)


@session_auth_required
def redirect_to_site(request):
    # TODO: Now that toolbar uses OAuth, this endpoint mostly just redirects with toolbar params
    # (token, actionId, etc.) in the hash. The domain-restriction is handled by OAuth redirect_uris.
    # Consider removing this in favor of building the redirect URL client-side.
    REDIRECT_TO_SITE_COUNTER.inc()
    team = request.user.team
    if not team:
        return HttpResponse(status=404)

    app_url = request.GET.get("appUrl") or (team.app_urls and team.app_urls[0])

    if not app_url:
        return HttpResponse(status=404)

    if not _user_can_access_toolbar(request.user, team):
        REDIRECT_TO_SITE_FAILED_COUNTER.inc()
        return HttpResponse("You don't have access to the toolbar for this project.", status=403)

    if not unparsed_hostname_in_allowed_url_list(team.app_urls, app_url):
        REDIRECT_TO_SITE_FAILED_COUNTER.inc()
        logger.error(
            "can_only_redirect_to_permitted_domain",
            permitted_domains=team.app_urls,
            app_url=app_url,
            team_id=team.id,
        )
        return redirect_to_toolbar_oauth_error(
            request,
            title="Domain not authorized",
            message="The toolbar cannot load on this domain because it is not in your project's authorized URLs.",
            unauthorized_url=app_url,
            status_code=403,
        )

    # Redirect to the form that was approved, not the caller's raw string.
    app_url = strip_url_userinfo(canonicalize_encoded_url(app_url))

    params = {
        "action": "ph_authorize",
        "token": team.api_token,
        "actionId": request.GET.get("actionId"),
        "experimentId": request.GET.get("experimentId"),
        "userIntent": request.GET.get("userIntent"),
        "toolbarVersion": "toolbar",
        "apiURL": request.build_absolute_uri("/")[:-1],
        "dataAttributes": team.data_attributes,
    }

    toolbar_flags_key = request.GET.get("toolbarFlagsKey")
    if toolbar_flags_key:
        params["toolbarFlagsKey"] = toolbar_flags_key

    if not settings.TEST and not os.environ.get("OPT_OUT_CAPTURE"):
        params["instrument"] = True
        params["userEmail"] = request.user.email
        params["distinctId"] = request.user.distinct_id

    # pass the empty string as the safe param so that `//` is encoded correctly.
    # see https://github.com/PostHog/posthog/issues/9671
    state = urllib.parse.quote(json.dumps(params), safe="")

    if str(request.GET.get("generateOnly")) in ["1", "yes", "true"]:
        return JsonResponse({"toolbarParams": state})
    else:
        return redirect("{}#__posthog={}".format(app_url, state))


@session_auth_required
def redirect_to_website(request):
    if is_impersonated(request):
        return JsonResponse({"detail": "End impersonation before signing in to posthog.com."}, status=403)

    team = request.user.team
    app_url = request.GET.get("appUrl") or (team.app_urls and team.app_urls[0])

    if not app_url:
        return HttpResponse(status=404)

    if not team or urllib.parse.urlparse(app_url).hostname not in PERMITTED_FORUM_DOMAINS:
        logger.error(
            "can_only_redirect_to_permitted_domain",
            permitted_domains=team.app_urls,
            app_url=app_url,
            team_id=team.id,
        )
        return HttpResponse(f"Can only redirect to a permitted domain.", status=403)

    token = ""

    # check if a strapi id is attached
    if request.user.strapi_id is None:
        response = requests.request(
            "POST",
            "https://squeak.posthog.cc/api/auth/local/register",
            json={
                "username": request.user.email,
                "email": request.user.email,
                "password": secrets.token_hex(32),
                "firstName": request.user.first_name,
                "lastName": request.user.last_name,
            },
            headers={"Content-Type": "application/json"},
            timeout=10,
        )

        if response.status_code == 200:
            json_data = response.json()
            token = json_data["jwt"]
            strapi_id = json_data["user"]["id"]
            request.user.strapi_id = strapi_id
            request.user.save()
        else:
            error_message = response.json()["error"]["message"]
            if response.text and error_message == "Email or Username are already taken":
                return redirect("https://posthog.com/auth?error=emailIsTaken")
    else:
        token = jwt.encode(
            {
                "id": request.user.strapi_id,
                "iat": int(time.time()),
                "exp": int((datetime.now() + timedelta(days=30)).timestamp()),
            },
            os.environ.get("JWT_SECRET_STRAPI", "random_fallback_secret"),
            algorithm="HS256",
        )

    # pass the empty string as the safe param so that `//` is encoded correctly.
    # see https://github.com/PostHog/posthog/issues/9671
    userData = urllib.parse.quote(json.dumps({"jwt": token}), safe="")

    return redirect("{}?userData={}&redirect={}".format("https://posthog.com/auth", userData, app_url))
