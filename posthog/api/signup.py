import json
import uuid as uuid_module
from datetime import timedelta
from typing import Any, Optional, TypedDict, Union, cast
from urllib.parse import quote, urlencode, urlparse

from django import forms
from django.conf import settings
from django.contrib.auth import login, password_validation
from django.contrib.sessions.backends.base import SessionBase, UpdateError
from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from django.db import IntegrityError, transaction
from django.shortcuts import redirect
from django.urls.base import reverse
from django.utils import timezone

import structlog
import posthoganalytics
from drf_spectacular.utils import OpenApiResponse
from rest_framework import exceptions, generics, permissions, response, serializers, status
from rest_framework.request import Request
from rest_framework.throttling import BaseThrottle
from rest_framework.views import APIView
from social_core.backends.base import BaseAuth
from social_core.exceptions import AuthFailed
from social_core.pipeline.partial import partial
from social_django.strategy import DjangoStrategy
from webauthn.helpers import base64url_to_bytes

from posthog.api.authentication import BrowserTokenField
from posthog.api.email_verification import (
    EmailVerificationCodeUndeliverable,
    email_verification_code_verifier,
    is_email_verification_disabled,
)
from posthog.api.mixins import ValidatedRequest, validated_request
from posthog.api.shared import UserBasicSerializer
from posthog.api.webauthn import (
    WEBAUTHN_SIGNUP_CREDENTIAL_KEY,
    WEBAUTHN_SIGNUP_EMAIL_KEY,
    WEBAUTHN_SIGNUP_USER_UUID_KEY,
)
from posthog.email import is_email_available
from posthog.event_usage import alias_invite_id, report_user_joined_organization, report_user_signed_up
from posthog.exceptions_capture import capture_exception
from posthog.helpers.ai_signup_attribution import classify_ai_signup
from posthog.helpers.email_utils import (
    EmailLookupHandler,
    EmailValidationHelper,
    reject_lookalike_email_characters,
    reject_plus_addressed_email,
    validate_display_name,
)
from posthog.helpers.oauth_pending_connection import (
    apply_pending_connection_onboarding_skip,
    read_pending_oauth_connection,
)
from posthog.helpers.sso import (
    IDP_SIGNUP_CONTINUATION_SESSION_KEY,
    IDP_SSO_BACKENDS,
    idp_authentication_is_fresh,
    idp_identity_key,
)
from posthog.helpers.verified_domain_enforcement import resolve_login_organization
from posthog.inbox_providers import InboxProvider, InboxProviderLookup
from posthog.models import (
    InviteExpiredException,
    Organization,
    OrganizationDomain,
    OrganizationInvite,
    OrganizationMembership,
    Team,
    User,
)
from posthog.models.identity_provider_config import ConfigScope, IdentityProviderConfig
from posthog.models.organization_invite import INVITE_DAYS_VALIDITY
from posthog.models.webauthn_credential import WebauthnCredential
from posthog.permissions import CanCreateOrg
from posthog.rate_limit import (
    SignupAttemptIPThrottle,
    SignupEmailPrecheckThrottle,
    SignupIPThrottle,
    SignupPasswordCheckBurstThrottle,
    SignupPasswordCheckSustainedThrottle,
    SignupResendInviteThrottle,
)
from posthog.tasks.workos_radar import report_attempt_success
from posthog.utils import get_can_create_org, get_trusted_client_ip, is_relative_url
from posthog.workos_radar import RadarAction, RadarAuthMethod, evaluate_auth_attempt, radar_client_id_for_signup

from products.authorization.backend.facade import api as authorization
from products.authorization.backend.facade.contracts import Resource, Subject
from products.authorization.backend.facade.enums import (
    Action as AuthorizationAction,
    ResourceType,
)
from products.demo.backend.facade.api import HedgeboxMatrix, MatrixManager
from products.growth.backend.temporal.signup_enrichment.trigger import start_signup_enrichment_workflow
from products.security.backend.facade.api import (
    REFUSAL_CODE as SECURITY_REFUSAL_CODE,
    access_refused as security_access_refused,
)
from products.security.backend.facade.contracts import SubjectInput as SecuritySubject
from products.security.backend.facade.enums import Surface as SecuritySurface

logger = structlog.get_logger(__name__)

# Says nothing about the rule that matched, so an abuser learns nothing from it. The code
# is what lets support trace the refusal to an access rule.
SIGNUP_BLOCKED_DETAIL = (
    "We couldn't complete your signup. If you think this is a mistake, contact support "
    f"and quote the code {SECURITY_REFUSAL_CODE}."
)

DELEGATED_ONBOARDING_NEXT = "/onboarding"

# No max_length on these: they are only compared against known AI sources, so an oversized value
# matches nothing, and a length error would refuse a signup over analytics data.
INITIAL_REFERRING_DOMAIN_HELP_TEXT = (
    "Domain that referred this browser on its first visit, as the PostHog JavaScript SDK recorded it. "
    "Used only to attribute the signup to an AI assistant."
)
INITIAL_UTM_SOURCE_HELP_TEXT = (
    "utm_source of this browser's first visit, as the PostHog JavaScript SDK recorded it. "
    "Used only to attribute the signup to an AI assistant."
)


def _save_session_with_recovery(session: SessionBase) -> None:
    """Persist session state and recover from missing-row session races."""
    try:
        session.save()
    except UpdateError:
        # If another request deleted/recreated this session row, create a new row for this request.
        session.create()


def verify_email_or_login(request: Request, user: User) -> bool:
    """Send a verification code, or log the user in when none is needed. Returns whether the user must verify."""
    if is_email_available() and not user.is_email_verified and not is_email_verification_disabled(user):
        try:
            email_verification_code_verifier.send_code(user)
        except EmailVerificationCodeUndeliverable:
            # The account already exists and signup still has work to do after this call, so the
            # refusal must not abort it. A resend from the verify page or the next login reports the failure.
            pass
        return True
    login(request, user, backend="django.contrib.auth.backends.ModelBackend")
    return False


def requested_next_url(request) -> str | None:
    """The `next_url` the client asked to land on, or None.

    Only a relative url is honored, so a signup response cannot redirect away from this domain.
    """
    next_url = request.data.get("next_url") if request and request.data else None
    return next_url if next_url and is_relative_url(next_url) else None


def next_url_unless_other_project(next_url: str | None, user: User | None) -> str | None:
    """`next_url`, or None when it names a project the user cannot open.

    A link to someone else's project would land a new user on the access denied screen
    instead of their own project. Pass `user=None` when the person has no organization yet.
    """
    if not next_url:
        return next_url
    path_parts = urlparse(next_url).path.strip("/").split("/")
    if len(path_parts) < 2 or path_parts[0] != "project":
        return next_url
    project_ref = path_parts[1]
    if not (project_ref.isdigit() or project_ref.startswith("phc_")):
        return next_url
    if user is None:
        return None
    teams = (
        Team.objects.filter(pk=int(project_ref))
        if project_ref.isdigit()
        else Team.objects.filter(api_token=project_ref)
    )
    team_id = teams.values_list("pk", flat=True).first()
    if team_id is None:
        return None
    can_open = authorization.check(
        resource=Resource(type=ResourceType.PROJECT, id=str(team_id)),
        action=AuthorizationAction.VIEW,
        subject=Subject(user_id=user.pk),
    )
    return next_url if can_open else None


def get_redirect_url(uuid: str, is_email_verified: bool, next_url: str | None = None) -> str:
    user = User.objects.get(uuid=uuid)

    require_email_verification = (
        is_email_available()
        and not is_email_verified
        and not is_email_verification_disabled(user)
        and not settings.DEMO
    )

    if require_email_verification:
        redirect_url = "/verify_email/" + uuid

        if next_url:
            redirect_url += "?next=" + quote(next_url, safe="")

        return redirect_url

    return next_url or "/"


class SignupSerializer(serializers.Serializer):
    _inbox_provider: InboxProvider | None = None

    first_name: serializers.Field = serializers.CharField(max_length=128)
    last_name: serializers.Field = serializers.CharField(max_length=128, required=False, allow_blank=True)
    email: serializers.Field = serializers.EmailField()
    password: serializers.Field = serializers.CharField(
        max_length=72, allow_null=True, required=False, allow_blank=True
    )
    organization_name: serializers.Field = serializers.CharField(max_length=64, required=False, allow_blank=True)
    role_at_organization: serializers.Field = serializers.CharField(
        max_length=128, required=False, allow_blank=True, default=""
    )
    referral_source: serializers.Field = serializers.CharField(max_length=1000, required=False, allow_blank=True)
    referral_source_ai_prompt: serializers.Field = serializers.CharField(
        max_length=1000, required=False, allow_blank=True
    )
    referral_source_influencer: serializers.Field = serializers.CharField(
        max_length=1000,
        required=False,
        allow_blank=True,
        help_text="The social media account or person that referred the user, asked when the referral source mentions a social network or creator channel.",
    )
    initial_referring_domain: serializers.Field = serializers.CharField(
        required=False, allow_blank=True, default="", help_text=INITIAL_REFERRING_DOMAIN_HELP_TEXT
    )
    initial_utm_source: serializers.Field = serializers.CharField(
        required=False, allow_blank=True, default="", help_text=INITIAL_UTM_SOURCE_HELP_TEXT
    )
    turnstile_token: serializers.Field = serializers.CharField(required=False, allow_blank=True, default="")
    challenge_nonce: serializers.Field = serializers.CharField(required=False, allow_blank=True, default="")
    radar_signals_id = BrowserTokenField(
        required=False,
        default="",
        help_text="Token from the WorkOS Radar browser script. It links the device signals the browser collected to this signup.",
    )

    # Slightly hacky: self vars for internal use
    is_social_signup: bool
    is_passkey_signup: bool
    _user: User
    _team: Team
    _organization: Organization

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.is_social_signup = False
        self.is_passkey_signup = False

    def get_fields(self) -> dict[str, serializers.Field]:
        fields = super().get_fields()
        if settings.DEMO:
            # There's no password in the demo env
            # To log in, a user just needs to attempt sign up with an email that's already in use
            fields.pop("password")
        return fields

    def validate_password(self, value):
        if value is not None and value != "":
            password_validation.validate_password(value)
        return value

    def validate_first_name(self, value: str) -> str:
        return validate_display_name(value)

    def validate_last_name(self, value: str) -> str:
        return validate_display_name(value)

    def validate_organization_name(self, value: str) -> str:
        return validate_display_name(value)

    def validate(self, data):
        request = self.context.get("request")
        passkey_credential = request.session.get(WEBAUTHN_SIGNUP_CREDENTIAL_KEY) if request else None
        password = data.get("password")

        # Password signup: if a password is provided, use it even if passkey data exists
        if password:
            pass
        # Passkey signup: credential in session, no password needed
        elif passkey_credential:
            self.is_passkey_signup = True
        # Social signup: password not required
        elif self.is_social_signup:
            pass
        # Demo mode: password not required
        elif settings.DEMO:
            pass
        # Regular signup: password required
        else:
            raise serializers.ValidationError(
                {"password": serializers.ErrorDetail("This field is required.", code="required")}
            )

        return data

    def validate_email(self, value):
        request = self.context.get("request")
        passkey_credential = request.session.get(WEBAUTHN_SIGNUP_CREDENTIAL_KEY) if request else None
        session_email = request.session.get(WEBAUTHN_SIGNUP_EMAIL_KEY) if request else None
        password = request.data.get("password") if request else None

        # For passkey signup (only if no password provided), use the email from session (already validated during registration)
        if passkey_credential and session_email and not password:
            if session_email.lower() != value.lower():
                raise serializers.ValidationError(
                    "Email does not match the email used for passkey registration", code="email_mismatch"
                )

            value = session_email

        reject_lookalike_email_characters(value)
        if not settings.DEMO:
            if not self.is_social_signup:
                reject_plus_addressed_email(value)
                if EmailValidationHelper.user_exists_with_stripped_alias(
                    value
                ) or EmailValidationHelper.user_exists_with_gmail_canonical(value):
                    raise serializers.ValidationError(
                        "There is already an account with this email address.", code="unique"
                    )
            elif EmailValidationHelper.user_exists(value):
                raise serializers.ValidationError("There is already an account with this email address.", code="unique")
        return value

    def is_email_auto_verified(self):
        if self.is_social_signup:
            return self.context["social_backend"] not in IDP_SSO_BACKENDS
        domain = self.validated_data.get("email", "").split("@")[-1].lower()
        return domain in settings.EMAIL_VERIFICATION_SKIP_FOR_DOMAINS

    def create(self, validated_data, **kwargs):
        if settings.DEMO:
            return self.enter_demo(validated_data)

        request = self.context["request"]
        passkey_credential = request.session.get(WEBAUTHN_SIGNUP_CREDENTIAL_KEY)
        password = validated_data.get("password")

        # If a password is provided, clear passkey session data and use password signup
        if password and passkey_credential:
            request.session.pop(WEBAUTHN_SIGNUP_CREDENTIAL_KEY, None)
            request.session.pop(WEBAUTHN_SIGNUP_EMAIL_KEY, None)
            request.session.pop(WEBAUTHN_SIGNUP_USER_UUID_KEY, None)
            _save_session_with_recovery(request.session)
            passkey_credential = None

        radar_attempt = None
        if not self.is_social_signup:
            auth_method = RadarAuthMethod.PASSKEY if passkey_credential else RadarAuthMethod.PASSWORD
            radar_attempt = evaluate_auth_attempt(
                request=request._request,
                email=validated_data["email"],
                action=RadarAction.SIGNUP,
                auth_method=auth_method,
                turnstile_token=validated_data.get("turnstile_token", ""),
                challenge_nonce=validated_data.get("challenge_nonce", ""),
                signals_id=validated_data.get("radar_signals_id", ""),
            )

        try:
            refused = security_access_refused(
                SecuritySubject(
                    email=validated_data["email"],
                    ip=get_trusted_client_ip(getattr(request, "_request", request)),
                ),
                SecuritySurface.SIGNUP,
                call_site="signup",
            )
        except Exception:
            logger.exception("security_access_check_site_failed", call_site="signup")
            refused = False
        if refused:
            raise exceptions.PermissionDenied(SIGNUP_BLOCKED_DETAIL, code=SECURITY_REFUSAL_CODE)

        is_instance_first_user: bool = not User.objects.exists()

        validated_data.pop("turnstile_token", None)
        validated_data.pop("challenge_nonce", None)
        validated_data.pop("radar_signals_id", None)

        default_org_name = f"{validated_data['first_name']}'s Organization"[:64]
        organization_name = validated_data.pop("organization_name", default_org_name)
        role_at_organization = validated_data.pop("role_at_organization", "")
        referral_source = validated_data.pop("referral_source", "")
        referral_source_ai_prompt = validated_data.pop("referral_source_ai_prompt", "")
        referral_source_influencer = validated_data.pop("referral_source_influencer", "")
        initial_referring_domain = validated_data.pop("initial_referring_domain", "")
        initial_utm_source = validated_data.pop("initial_utm_source", "")

        # For passkey signup, set password to None and use the pre-generated UUID
        if passkey_credential:
            validated_data["password"] = None
            user_uuid_str = request.session.get(WEBAUTHN_SIGNUP_USER_UUID_KEY)
            if user_uuid_str:
                validated_data["uuid"] = uuid_module.UUID(user_uuid_str)

        try:
            with transaction.atomic():
                self._organization, self._team, self._user = User.objects.bootstrap(
                    organization_name=organization_name,
                    create_team=self.create_team,
                    is_staff=is_instance_first_user,
                    is_email_verified=self.is_email_auto_verified(),
                    role_at_organization=role_at_organization,
                    **validated_data,
                )

                # Create WebauthnCredential from session data for passkey signup
                if passkey_credential:
                    WebauthnCredential.objects.create(
                        user=self._user,
                        credential_id=base64url_to_bytes(passkey_credential["credential_id"]),
                        public_key=base64url_to_bytes(passkey_credential["public_key"]),
                        algorithm=passkey_credential["algorithm"],
                        counter=passkey_credential["sign_count"],
                        transports=passkey_credential.get("transports", []),
                        verified=True,
                        label="Passkey",
                    )
                    # Self-created during signup, so it counts as already-acknowledged for the
                    # credential review interstitial. Otherwise the user would be asked to revoke
                    # the only credential they just minted to log in with.
                    self._user.credentials_reviewed_at = timezone.now()
                    self._user.save(update_fields=["credentials_reviewed_at"])

        except IntegrityError as e:
            # This can happen if:
            # 1. A user with this email was created between validation and creation (race condition)
            # 2. For passkey signup, a user was created after passkey registration but before signup completion
            # 3. A user is created with uuid that another user has
            logger.warning(
                "signup_integrity_error",
                email=validated_data.get("email"),
                is_passkey_signup=bool(passkey_credential),
                error=str(e),
            )
            raise exceptions.ValidationError(
                {"email": "There is already an account with this email address."},
                code="unique",
            )

        # Clear passkey signup session data
        if passkey_credential:
            request.session.pop(WEBAUTHN_SIGNUP_CREDENTIAL_KEY, None)
            request.session.pop(WEBAUTHN_SIGNUP_EMAIL_KEY, None)
            request.session.pop(WEBAUTHN_SIGNUP_USER_UUID_KEY, None)
            _save_session_with_recovery(request.session)

        user = self._user
        report_attempt_success(radar_attempt)
        oauth_connection = read_pending_oauth_connection(request)
        if oauth_connection is not None:
            apply_pending_connection_onboarding_skip(user, self._organization, oauth_connection)

        report_user_signed_up(
            user,
            is_instance_first_user=is_instance_first_user,
            is_organization_first_user=True,
            new_onboarding_enabled=(not self._organization.setup_section_2_completed),
            backend_processor="OrganizationSignupSerializer",
            user_analytics_metadata=user.get_analytics_metadata(),
            org_analytics_metadata=user.organization.get_analytics_metadata() if user.organization else None,
            role_at_organization=role_at_organization,
            referral_source=referral_source,
            referral_source_ai_prompt=referral_source_ai_prompt,
            referral_source_influencer=referral_source_influencer,
            oauth_connection=oauth_connection,
            ai_signup_attribution=classify_ai_signup(
                oauth_connection=oauth_connection,
                referral_source=referral_source,
                initial_referring_domain=initial_referring_domain,
                initial_utm_source=initial_utm_source,
            ),
        )

        # Fire-and-forget real-time enrichment for onboarding routing. Fully guarded and
        # never raises, so it cannot block or fail signup.
        start_signup_enrichment_workflow(
            organization_id=str(self._organization.id),
            distinct_id=user.distinct_id,
            email=user.email,
            role_at_organization=role_at_organization,
            # Trusted-proxy-validated: a spoofed X-Forwarded-For must not pick the scored country.
            ip_address=get_trusted_client_ip(request),
        )

        if not (self.is_social_signup and self.context["social_backend"] in IDP_SSO_BACKENDS):
            inbox_lookup = InboxProviderLookup.start(user.email)
            if verify_email_or_login(request, user):
                self._inbox_provider = inbox_lookup.result()

        return user

    def enter_demo(self, validated_data) -> User:
        """Demo signup/login flow."""
        email = validated_data["email"]
        first_name = validated_data["first_name"]
        organization_name = validated_data["organization_name"]
        # In the demo env, social signups gets staff privileges
        # - grep SOCIAL_AUTH_GOOGLE_OAUTH2_WHITELISTED_DOMAINS for more info
        is_staff = self.is_social_signup
        matrix = HedgeboxMatrix()
        manager = MatrixManager(matrix, use_pre_save=True)
        with transaction.atomic():
            (
                self._organization,
                self._team,
                self._user,
            ) = manager.ensure_account_and_save(email, first_name, organization_name, is_staff=is_staff)

        login(
            self.context["request"],
            self._user,
            backend="django.contrib.auth.backends.ModelBackend",
        )
        return self._user

    def create_team(self, organization: Organization, user: User) -> Team:
        return Team.objects.create_with_data(initiating_user=user, organization=organization)

    def to_representation(self, instance) -> dict:
        next_url = next_url_unless_other_project(requested_next_url(self.context.get("request")), instance)
        data = UserBasicSerializer(instance=instance).data
        data["redirect_url"] = get_redirect_url(data["uuid"], data["is_email_verified"], next_url)
        data["inbox_provider"] = self._inbox_provider
        return data


class SignupEmailPrecheckSerializer(serializers.Serializer):
    email: serializers.Field = serializers.EmailField()


class PendingInvitePayload(TypedDict):
    organization_name: str


def _get_pending_invite_for_email(email: str) -> Optional[OrganizationInvite]:
    # Pre-filter in SQL to a generous validity window for efficiency, then defer to the
    # model's `is_expired` for the authoritative check so any future expansion of that
    # method (e.g. revocation flag) automatically applies here.
    invites = (
        OrganizationInvite.objects.filter(
            target_email__iexact=email,
            created_at__gt=timezone.now() - timedelta(days=INVITE_DAYS_VALIDITY),
        )
        .select_related("organization")
        .order_by("-created_at")
    )
    return next((i for i in invites if not i.is_expired()), None)


class SignupEmailPrecheckViewset(generics.GenericAPIView):
    serializer_class = SignupEmailPrecheckSerializer
    permission_classes = (permissions.AllowAny,)
    throttle_classes = [] if settings.E2E_TESTING else [SignupEmailPrecheckThrottle]

    def post(self, request: Request, *args: Any, **kwargs: Any) -> response.Response:
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        email = serializer.validated_data["email"]
        email_exists = False
        if not settings.DEMO:
            # Mirror SignupSerializer.validate_email. Without this the form clears the email step,
            # the user fills in the rest, and only then hits the rejection on submit.
            reject_plus_addressed_email(email)
            reject_lookalike_email_characters(email)
            email_exists = (
                EmailValidationHelper.user_exists_with_stripped_alias(email)
                or EmailValidationHelper.user_exists_with_gmail_canonical(email)
                # The alias checks only see active accounts, but the email column is unique across
                # all of them, so a deactivated account would otherwise fail signup at the last step
                or EmailLookupHandler.get_user_by_email(email, is_active=None) is not None
            )
        if email_exists:
            return response.Response(
                {
                    "email_exists": True,
                    "code": "account_exists",
                    "detail": "There is already an account with this email address.",
                },
                status=status.HTTP_409_CONFLICT,
            )
        invite = _get_pending_invite_for_email(email)
        pending_invite: Optional[PendingInvitePayload] = None
        if invite is not None:
            # We deliberately do NOT return the invite UUID here. The signup form shows a
            # nudge banner, and the user has to round-trip through the invite email to
            # actually accept — preserving the pre-PR security property that only the
            # mailbox owner can consume the invite.
            pending_invite = {"organization_name": invite.organization.name}
        body: dict[str, Any] = {"email_exists": False, "pending_invite": pending_invite}
        if radar_client_id := radar_client_id_for_signup():
            body["radar_client_id"] = radar_client_id
        return response.Response(body, status=status.HTTP_200_OK)


class SignupPasswordCheckSerializer(serializers.Serializer):
    password: serializers.Field = serializers.CharField(
        max_length=72,
        help_text=(
            "The password chosen on the signup form. It is checked with the rules that signup applies, "
            "including the list of passwords found in known data breaches. It is not stored."
        ),
    )

    def validate_password(self, value: str) -> str:
        password_validation.validate_password(value)
        return value


class SignupPasswordCheckViewset(APIView):
    permission_classes = (permissions.AllowAny,) if settings.E2E_TESTING else (CanCreateOrg,)
    throttle_classes = (
        [] if settings.E2E_TESTING else [SignupPasswordCheckBurstThrottle, SignupPasswordCheckSustainedThrottle]
    )
    # Codegen only: the `x-internal` extension below keeps this view out of the public API docs.
    include_in_api_docs = True

    @validated_request(
        request_serializer=SignupPasswordCheckSerializer,
        responses={
            204: OpenApiResponse(description="The password passes every rule that signup applies."),
            400: OpenApiResponse(
                description=(
                    "The password fails a signup rule. `attr` is `password`, and `code` names the rule, "
                    "such as `password_too_short`, `password_too_weak` or `password_compromised`."
                )
            ),
            429: OpenApiResponse(description="Too many password checks from this IP address."),
        },
        summary="Check a password for a new account",
        description=(
            "Checks a password with the rules that signup applies, so the signup form can refuse it "
            "before the person fills in their profile. Creates no account and stores nothing."
        ),
        extensions={"x-product": "core", "x-internal": True},
    )
    def post(self, request: ValidatedRequest) -> response.Response:
        return response.Response(status=status.HTTP_204_NO_CONTENT)


class SignupResendInviteSerializer(serializers.Serializer):
    email: serializers.Field = serializers.EmailField()


class SignupResendInviteViewset(generics.GenericAPIView):
    """Re-send the existing invite email for a given address, if one exists.

    Pairs with the precheck nudge banner: a user who landed on /signup with a pending invite
    can ask PostHog to re-deliver the original invite email. Returns the same shape whether
    or not an invite exists, but precheck has already disclosed the existence — this endpoint
    just makes the round-trip via email easier.
    """

    serializer_class = SignupResendInviteSerializer
    permission_classes = (permissions.AllowAny,)
    throttle_classes = [] if settings.E2E_TESTING else [SignupResendInviteThrottle]

    def post(self, request: Request, *args: Any, **kwargs: Any) -> response.Response:
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        email = serializer.validated_data["email"]
        invite = _get_pending_invite_for_email(email)
        if invite is not None and is_email_available():
            from posthog.tasks.email import send_invite

            send_invite.apply_async(kwargs={"invite_id": str(invite.id)})
        return response.Response({"sent": invite is not None}, status=status.HTTP_200_OK)


class SignupViewset(generics.CreateAPIView):
    serializer_class = SignupSerializer
    # Enables E2E testing of signup flow
    permission_classes = (permissions.AllowAny,) if settings.E2E_TESTING else (CanCreateOrg,)
    throttle_classes = [] if settings.E2E_TESTING else [SignupAttemptIPThrottle, SignupIPThrottle]

    account_created = False

    def get_throttles(self) -> list[BaseThrottle]:
        # DRF builds new instances per call, and only the ones that checked this request know its reserved slot
        if not hasattr(self, "_throttles"):
            self._throttles = super().get_throttles()
        return self._throttles

    def perform_create(self, serializer: serializers.BaseSerializer) -> None:
        try:
            super().perform_create(serializer)
        finally:
            # The account commits before the verification email goes out, so a later failure still counts.
            self.account_created = getattr(serializer, "_user", None) is not None

    def handle_exception(self, exc: Exception) -> response.Response:
        if not self.account_created:
            for throttle in self.get_throttles():
                if isinstance(throttle, SignupIPThrottle):
                    throttle.release()
        return super().handle_exception(exc)


class InviteSignupSerializer(serializers.Serializer):
    first_name: serializers.Field = serializers.CharField(max_length=128, required=False)
    password: serializers.Field = serializers.CharField(max_length=72, required=False)
    role_at_organization: serializers.Field = serializers.CharField(
        max_length=128, required=False, allow_blank=True, default=""
    )
    turnstile_token: serializers.Field = serializers.CharField(required=False, allow_blank=True, default="")
    challenge_nonce: serializers.Field = serializers.CharField(required=False, allow_blank=True, default="")
    radar_signals_id = BrowserTokenField(
        required=False,
        default="",
        help_text="Token from the WorkOS Radar browser script. It links the device signals the browser collected to this signup.",
    )

    def validate_password(self, value):
        password_validation.validate_password(value)
        return value

    def validate_first_name(self, value: str) -> str:
        return validate_display_name(value)

    def to_representation(self, instance):
        next_url = requested_next_url(self.context.get("request"))
        # Setup-delegation invites hand off onboarding to the invitee - route them straight into
        # onboarding instead of the default post-signup landing page, otherwise the sceneLogic
        # redirect race can drop them on the homepage.
        if self.context.get("delegated_onboarding"):
            next_url = "/onboarding"
        data = UserBasicSerializer(instance=instance).data
        data["redirect_url"] = get_redirect_url(data["uuid"], data["is_email_verified"], next_url)
        return data

    def validate(self, data: dict[str, Any]) -> dict[str, Any]:
        request = self.context.get("request")
        passkey_credential = request.session.get(WEBAUTHN_SIGNUP_CREDENTIAL_KEY) if request else None

        if not request or not request.user.is_authenticated:
            # If there's no authenticated user and we're creating a new one, attributes are required.

            required_fields = ["first_name"]
            if not passkey_credential:
                required_fields.append("password")

            for attr in required_fields:
                if not data.get(attr):
                    raise serializers.ValidationError({attr: "This field is required."}, code="required")

        return data

    def create(self, validated_data, **kwargs):
        if "view" not in self.context or not self.context["view"].kwargs.get("invite_id"):
            raise serializers.ValidationError("Please provide an invite ID to continue.")

        user: Optional[User] = None
        is_new_user: bool = False

        role_at_organization = validated_data.pop("role_at_organization", "")

        request = self.context["request"]
        passkey_credential = request.session.get(WEBAUTHN_SIGNUP_CREDENTIAL_KEY)
        session_email = request.session.get(WEBAUTHN_SIGNUP_EMAIL_KEY)
        session_user_uuid = request.session.get(WEBAUTHN_SIGNUP_USER_UUID_KEY)

        # If a password is provided, clear passkey session data and use password signup
        if validated_data.get("password") and passkey_credential:
            request.session.pop(WEBAUTHN_SIGNUP_CREDENTIAL_KEY, None)
            request.session.pop(WEBAUTHN_SIGNUP_EMAIL_KEY, None)
            request.session.pop(WEBAUTHN_SIGNUP_USER_UUID_KEY, None)
            _save_session_with_recovery(request.session)
            passkey_credential = None
            session_email = None
            session_user_uuid = None

        if request.user.is_authenticated:
            user = cast(User, request.user)

        invite_id = self.context["view"].kwargs.get("invite_id")

        try:
            # nosemgrep: idor-lookup-without-org, idor-taint-user-input-to-org-model (invite UUID serves as auth token)
            invite: OrganizationInvite = OrganizationInvite.objects.select_related("organization").get(id=invite_id)
        except (OrganizationInvite.DoesNotExist, ValidationError):
            raise serializers.ValidationError("The provided invite ID is not valid.")

        radar_attempt = None
        if not user and invite.target_email:
            auth_method = RadarAuthMethod.PASSKEY if passkey_credential else RadarAuthMethod.PASSWORD
            radar_attempt = evaluate_auth_attempt(
                request=request._request,
                email=invite.target_email,
                action=RadarAction.SIGNUP,
                auth_method=auth_method,
                turnstile_token=validated_data.get("turnstile_token", ""),
                challenge_nonce=validated_data.get("challenge_nonce", ""),
                signals_id=validated_data.get("radar_signals_id", ""),
            )

        validated_data.pop("turnstile_token", None)
        validated_data.pop("challenge_nonce", None)
        validated_data.pop("radar_signals_id", None)

        # Only check SSO enforcement if we're not already logged in
        if (
            not user
            and invite.target_email
            and OrganizationDomain.objects.get_sso_enforcement_for_email_address(invite.target_email)
        ):
            raise serializers.ValidationError(
                "Sign up with a password is disabled because SSO login is enforced for this domain. Please log in with your SSO credentials.",
                code="sso_enforced",
            )

        # The check above keys on the email's own domain; this one keys on the org:
        # an org that requires a verified email domain only admits members on its verified domains,
        # so a pre-existing outside-domain invite can't be accepted.
        if invite.target_email and OrganizationDomain.objects.is_email_blocked_by_domain_enforcement(
            invite.target_email, invite.organization
        ):
            raise serializers.ValidationError(
                "This organization only allows members with a verified email domain. Please use an email address on one of the organization's domains.",
                code="verified_domain_required",
            )

        # Runs for both branches below: an already signed-in user accepting an invite never hits
        # the "not user" branch, so this must not live inside it.
        try:
            refused = security_access_refused(
                SecuritySubject(
                    email=(user.email if user else invite.target_email) or "",
                    user_uuid=str(user.uuid) if user else None,
                    ip=get_trusted_client_ip(getattr(self.context["request"], "_request", self.context["request"])),
                ),
                SecuritySurface.SIGNUP,
                call_site="invite_signup",
            )
        except Exception:
            logger.exception("security_access_check_site_failed", call_site="invite_signup")
            refused = False
        if refused:
            raise exceptions.PermissionDenied(SIGNUP_BLOCKED_DETAIL, code=SECURITY_REFUSAL_CODE)

        with transaction.atomic():
            if not user:
                is_new_user = True
                if passkey_credential and (not session_email or not session_user_uuid):
                    raise serializers.ValidationError(
                        "Passkey signup session expired. Please register your passkey again.",
                        code="passkey_session_expired",
                    )

                if (
                    passkey_credential
                    and session_email
                    and invite.target_email
                    and session_email.lower() != invite.target_email.lower()
                    and not validated_data.get("password")
                ):
                    raise serializers.ValidationError(
                        "Email does not match the email used for passkey registration", code="email_mismatch"
                    )

                try:
                    if passkey_credential and not validated_data.get("password"):
                        validated_data.pop("password", None)
                        password = None
                    else:
                        password = validated_data.pop("password")
                    first_name = validated_data.pop("first_name")
                    extra_fields: dict[str, Any] = {**validated_data}
                    if passkey_credential and session_user_uuid and not password:
                        extra_fields["uuid"] = uuid_module.UUID(session_user_uuid)

                    invite_email = invite.target_email
                    if not invite_email:
                        raise serializers.ValidationError("Invite is missing a target email")

                    user = User.objects.create_user(
                        invite_email,
                        password,
                        first_name,
                        is_email_verified=False,
                        role_at_organization=role_at_organization,
                        **extra_fields,
                    )
                except IntegrityError:
                    raise serializers.ValidationError(
                        f"There already exists an account with email address {invite.target_email}. Please log in instead."
                    )

            # Capture the delegation flag BEFORE invite.use(): use() deletes the invite row,
            # so the in-memory boolean is the only safe source of truth for any post-use
            # branching. A future refactor adding refresh_from_db() here would otherwise
            # silently drop delegated invitees on the homepage instead of routing them into
            # onboarding.
            is_delegation = bool(invite.is_setup_delegation)
            try:
                invite.use(user)
            except ValueError as e:
                raise serializers.ValidationError(str(e))

            if is_delegation:
                self.context["delegated_onboarding"] = True

            if passkey_credential:
                WebauthnCredential.objects.create(
                    user=user,
                    credential_id=base64url_to_bytes(passkey_credential["credential_id"]),
                    public_key=base64url_to_bytes(passkey_credential["public_key"]),
                    algorithm=passkey_credential["algorithm"],
                    counter=passkey_credential["sign_count"],
                    transports=passkey_credential.get("transports", []),
                    verified=True,
                    label="Passkey",
                )
                # Treat the passkey as the user's 2FA factor when the org enforces 2FA. Otherwise
                # they land behind an undismissable setup modal that only offers TOTP enrollment
                if invite.organization.enforce_2fa and not user.passkeys_enabled_for_2fa:
                    user.passkeys_enabled_for_2fa = True
                    user.save(update_fields=["passkeys_enabled_for_2fa"])
                # Self-created during invite signup; treat as already-acknowledged so the
                # credential review interstitial doesn't ask the user to revoke their own passkey.
                user.credentials_reviewed_at = timezone.now()
                user.save(update_fields=["credentials_reviewed_at"])

        if is_new_user:
            report_attempt_success(radar_attempt)
            oauth_connection = read_pending_oauth_connection(request)
            # A delegated invitee is the teammate asked to run onboarding, so they keep it.
            if oauth_connection is not None and not is_delegation:
                apply_pending_connection_onboarding_skip(user, invite.organization, oauth_connection)

            verify_email_or_login(self.context["request"], user)

            report_user_signed_up(
                user,
                is_instance_first_user=False,
                is_organization_first_user=False,
                new_onboarding_enabled=(not invite.organization.setup_section_2_completed),
                backend_processor="OrganizationInviteSignupSerializer",
                user_analytics_metadata=user.get_analytics_metadata(),
                org_analytics_metadata=user.organization.get_analytics_metadata() if user.organization else None,
                role_at_organization=role_at_organization,
                oauth_connection=oauth_connection,
                referral_source="signed up from invite link",
            )

        else:
            report_user_joined_organization(organization=invite.organization, current_user=user)

        alias_invite_id(user, str(invite.id))

        if passkey_credential:
            request.session.pop(WEBAUTHN_SIGNUP_CREDENTIAL_KEY, None)
            request.session.pop(WEBAUTHN_SIGNUP_EMAIL_KEY, None)
            request.session.pop(WEBAUTHN_SIGNUP_USER_UUID_KEY, None)
            _save_session_with_recovery(request.session)

        return user


class InviteSignupViewset(generics.CreateAPIView):
    serializer_class = InviteSignupSerializer
    permission_classes = (permissions.AllowAny,)

    def get_throttles(self) -> list[BaseThrottle]:
        throttles = super().get_throttles()
        # The GET only loads the invite page, so page loads do not spend the signup attempts.
        if self.request.method == "POST" and not settings.E2E_TESTING:
            throttles.append(SignupAttemptIPThrottle())
        return throttles

    def get(self, request, *args, **kwargs):
        """
        Pre-validates an invite code.
        """

        invite_id = kwargs.get("invite_id")

        if not invite_id:
            raise exceptions.ValidationError("Please provide an invite ID to continue.")

        try:
            # nosemgrep: idor-lookup-without-org, idor-taint-user-input-to-org-model (invite UUID serves as auth token)
            invite: OrganizationInvite = OrganizationInvite.objects.get(id=invite_id)
        except (OrganizationInvite.DoesNotExist, ValidationError):
            raise serializers.ValidationError("The provided invite ID is not valid.")

        user = request.user if request.user.is_authenticated else None

        invite.validate(
            user=user,
            invite_email=invite.target_email,
            request_path=f"/signup/{invite_id}",
        )

        body: dict[str, Any] = {
            "id": str(invite.id),
            "target_email": invite.target_email,
            "first_name": invite.first_name,
            "organization_name": invite.organization.name,
        }
        # A signed-in user joins without a signup, and Radar checks only a signup
        if user is None and (radar_client_id := radar_client_id_for_signup()):
            body["radar_client_id"] = radar_client_id
        return response.Response(body)


# Social Signup
# views & serializers
class SocialSignupSerializer(serializers.Serializer):
    """
    Signup serializer when the account is created using social authentication.
    Pre-processes information not obtained from SSO provider to create organization.
    """

    organization_name: serializers.Field = serializers.CharField(max_length=64)
    first_name: serializers.Field = serializers.CharField(max_length=128)
    role_at_organization: serializers.Field = serializers.CharField(
        max_length=123, required=False, allow_blank=True, default=""
    )
    referral_source: serializers.Field = serializers.CharField(
        max_length=1000, required=False, allow_blank=True, default=""
    )
    referral_source_ai_prompt: serializers.Field = serializers.CharField(
        max_length=1000, required=False, allow_blank=True, default=""
    )
    referral_source_influencer: serializers.Field = serializers.CharField(
        max_length=1000,
        required=False,
        allow_blank=True,
        default="",
        help_text="The social media account or person that referred the user, asked when the referral source mentions a social network or creator channel.",
    )
    initial_referring_domain: serializers.Field = serializers.CharField(
        required=False, allow_blank=True, default="", help_text=INITIAL_REFERRING_DOMAIN_HELP_TEXT
    )
    initial_utm_source: serializers.Field = serializers.CharField(
        required=False, allow_blank=True, default="", help_text=INITIAL_UTM_SOURCE_HELP_TEXT
    )

    def validate_first_name(self, value: str) -> str:
        return validate_display_name(value)

    def validate_organization_name(self, value: str) -> str:
        return validate_display_name(value)

    def create(self, validated_data, **kwargs):
        request = self.context["request"]

        if not request.session.get("backend"):
            raise serializers.ValidationError(
                "Inactive social login session. Go to /login and log in before continuing."
            )

        from social_django.models import Partial

        partial = Partial.objects.filter(token=request.session.get("partial_pipeline_token")).first()
        email = partial.data.get("kwargs", {}).get("details", {}).get("email") if partial else None
        if (
            partial is None
            or not email
            or partial.backend != request.session["backend"]
            or email != request.session.get("email")
            or (
                partial.backend in IDP_SSO_BACKENDS
                and not idp_authentication_is_fresh(partial.data.get("kwargs", {}).get("idp_authenticated_at"))
            )
            or (partial.backend in IDP_SSO_BACKENDS and not is_email_available(with_absolute_urls=True))
        ):
            raise serializers.ValidationError("Please log in again to verify your email.")

        organization_name = validated_data["organization_name"]
        role_at_organization = validated_data["role_at_organization"]
        referral_source = validated_data.get("referral_source", "")
        referral_source_ai_prompt = validated_data.get("referral_source_ai_prompt", "")
        referral_source_influencer = validated_data.get("referral_source_influencer", "")
        first_name = validated_data["first_name"]

        serializer = SignupSerializer(
            data={
                "organization_name": organization_name,
                "first_name": first_name,
                "email": email,
                "password": None,
                "role_at_organization": role_at_organization,
                "referral_source": referral_source,
                "referral_source_ai_prompt": referral_source_ai_prompt,
                "referral_source_influencer": referral_source_influencer,
                "initial_referring_domain": validated_data.get("initial_referring_domain", ""),
                "initial_utm_source": validated_data.get("initial_utm_source", ""),
            },
            context={"request": request, "social_backend": partial.backend},
        )
        serializer.is_social_signup = True

        serializer.is_valid(raise_exception=True)
        user = serializer.save()
        partial.data["kwargs"]["user"] = user.pk
        partial.save(update_fields=["data"])
        logger.info(
            f"social_create_user_signup",
            full_name_len=len(first_name),
            email_len=len(email),
            user=user.id,
        )

        if partial.backend in IDP_SSO_BACKENDS:
            request.session[IDP_SIGNUP_CONTINUATION_SESSION_KEY] = partial.token
        return {"continue_url": reverse("social:complete", args=[partial.backend])}

    def to_representation(self, instance: Any) -> Any:
        return self.instance


class SocialSignupViewset(generics.CreateAPIView):
    serializer_class = SocialSignupSerializer
    permission_classes = (CanCreateOrg,)


class TeamInviteSurrogate:
    """This reimplements parts of OrganizationInvite that enable compatibility with the old Team.signup_token."""

    def __init__(self, signup_token: str):
        team = Team.objects.select_related("organization").get(signup_token=signup_token)
        self.organization = team.organization

    def validate(*args, **kwargs) -> bool:
        return True

    def use(self, user: Any, *args, **kwargs) -> None:
        user.join(organization=self.organization)


class CompanyNameForm(forms.Form):
    companyName = forms.CharField(max_length=64)
    emailOptIn = forms.BooleanField(required=False)


def lookup_invite_for_saml(email: str, saml_relay_state: str) -> Optional[OrganizationInvite]:
    # The assertion round-trips the IdP config's `saml_relay_state`, which the SAML backend has
    # already resolved to a config to validate the response. Resolve the organization the same way:
    # the identifier holds a domain id on configs created before it moved onto the config, and that
    # domain may since have been deleted out from under a config its siblings still back.
    # nosemgrep: idor-lookup-without-org (identifier from an already-verified SAML response)
    config = IdentityProviderConfig.objects.filter(saml_relay_state=saml_relay_state).first()
    if config is None:
        return None
    # An existing member cannot use an invite, because `OrganizationInvite.validate` rejects one for
    # them, either as expired or as a duplicate membership. The caller raises that rejection inside
    # the social-auth pipeline, which answers the login with a 500, so report no invite instead.
    if OrganizationMembership.objects.filter(
        organization_id=config.organization_id, user__email__iexact=email
    ).exists():
        return None
    # An email can hold more than one pending invite in an organization, so use the unexpired one with the
    # highest level. An expired invite fails the same validation as a duplicate membership above.
    return (
        OrganizationInvite.objects.filter(
            target_email__iexact=email,
            organization_id=config.organization_id,
            created_at__gt=timezone.now() - timedelta(days=INVITE_DAYS_VALIDITY),
        )
        .order_by("-level", "-created_at")
        .first()
    )


def signup_refused(email: str, *, call_site: str) -> bool:
    """Whether an enforced signup rule refuses a new account for this email. Never raises.

    For signup paths that a partner's server drives, so there is no person's IP to check.
    """
    try:
        return security_access_refused(SecuritySubject(email=email), SecuritySurface.SIGNUP, call_site=call_site)
    except Exception:
        logger.exception("security_access_check_site_failed", call_site=call_site)
        return False


def _refuse_blocked_sso_join(strategy: DjangoStrategy, backend: BaseAuth, email: str, user: Optional[User]) -> None:
    """Refuse an SSO signup or organization join that an enforced signup rule blocks.

    Invite and verified-domain joins over SSO never reach the signup serializers, so they run this
    check themselves, right before an account is created or joins an organization.
    """
    try:
        refused = security_access_refused(
            SecuritySubject(
                email=(user.email if user else email) or "",
                user_uuid=str(user.uuid) if user else None,
                ip=get_trusted_client_ip(strategy.request),
            ),
            SecuritySurface.SIGNUP,
            call_site="sso_signup",
        )
    except Exception:
        logger.exception("security_access_check_site_failed", call_site="sso_signup")
        refused = False
    if refused:
        raise AuthFailed(backend, SIGNUP_BLOCKED_DETAIL)


def process_social_invite_signup(
    strategy: DjangoStrategy,
    invite_id: str,
    email: str,
    full_name: str,
    user: Optional[User] = None,
    *,
    backend: BaseAuth,
) -> Optional[User]:
    try:
        # nosemgrep: idor-lookup-without-org (invite UUID from server session serves as auth token)
        invite: Union[OrganizationInvite, TeamInviteSurrogate] = OrganizationInvite.objects.select_related(
            "organization"
        ).get(id=invite_id)
    except (OrganizationInvite.DoesNotExist, ValidationError):
        try:
            invite = TeamInviteSurrogate(invite_id)
        except Team.DoesNotExist:
            return None
        # Legacy team signup tokens bind to no email and never expire, so this branch must run the
        # domain gate itself — real invites get it upstream via their resolved organization.
        if OrganizationDomain.objects.is_email_blocked_by_domain_enforcement(email, invite.organization):
            return None

    _refuse_blocked_sso_join(strategy, backend, email, user)

    # Capture before invite.use() — use() deletes the invite row, so the in-memory boolean is
    # the only safe source of truth for delegation routing.
    is_delegation = bool(getattr(invite, "is_setup_delegation", False))
    if user:
        invite.validate(user=user, email=email)
        invite.use(user, prevalidated=True)
        if is_delegation:
            strategy.session_set("next", DELEGATED_ONBOARDING_NEXT)
        return user
    else:
        invite.validate(user=None, email=email)

        try:
            _user = strategy.create_user(
                email=email,
                first_name=full_name,
                password=None,
                is_email_verified=backend.name not in IDP_SSO_BACKENDS,
            )
            invite.use(_user, prevalidated=True)
        except Exception as e:
            capture_exception(e)
            message = "Account unable to be created. This account may already exist. Please try again or use different credentials."
            raise AuthFailed(backend, message)

        if is_delegation:
            strategy.session_set("next", DELEGATED_ONBOARDING_NEXT)
        return _user


def _pending_domain_invite(email: str, domain: OrganizationDomain) -> Optional[OrganizationInvite]:
    # An email can hold more than one pending invite in an organization, so accept
    # the one with the highest level.
    return (
        OrganizationInvite.objects.filter(
            target_email__iexact=email,
            organization_id=domain.organization_id,
            created_at__gt=timezone.now() - timedelta(days=INVITE_DAYS_VALIDITY),
        )
        .order_by("-level", "-created_at")
        .first()
    )


def process_social_domain_jit_provisioning_signup(
    strategy: DjangoStrategy, email: str, full_name: str, user: Optional[User] = None, *, backend: BaseAuth
) -> Optional[User]:
    # Check if the user is on an allowed domain
    domain = email.split("@")[-1]
    try:
        logger.info(f"process_social_domain_jit_provisioning_signup", domain=domain)
        domain_instance = OrganizationDomain.objects.get(domain__iexact=domain)
    except OrganizationDomain.DoesNotExist:
        logger.info(
            f"process_social_domain_jit_provisioning_signup_domain_does_not_exist",
            domain=domain,
        )
        return user
    else:
        scim_enabled = (
            domain_instance.identity_provider_configs_for_scope(ConfigScope.SCIM).filter(scim_enabled=True).exists()
        )
        logger.info(
            f"process_social_domain_jit_provisioning_signup_domain_exists",
            domain=domain,
            is_verified=domain_instance.is_verified,
            jit_provisioning_enabled=domain_instance.jit_provisioning_enabled,
            scim_enabled=scim_enabled,
        )
        if domain_instance.is_verified and domain_instance.jit_provisioning_enabled:
            if not user or not user.organizations.filter(pk=domain_instance.organization_id).exists():
                _refuse_blocked_sso_join(strategy, backend, email, user)
            if not user:
                try:
                    invite = _pending_domain_invite(email, domain_instance)
                    if invite is None:
                        raise OrganizationInvite.DoesNotExist()
                    invite.validate(user=None, email=email)
                    # Capture before invite.use() deletes the invite row.
                    is_delegation = bool(getattr(invite, "is_setup_delegation", False))

                    try:
                        user = strategy.create_user(
                            email=email,
                            first_name=full_name,
                            password=None,
                            is_email_verified=backend.name not in IDP_SSO_BACKENDS,
                        )
                        assert isinstance(user, User)  # type hinting
                        invite.use(user, prevalidated=True)
                    except Exception as e:
                        capture_exception(e)
                        message = "Account unable to be created. This account may already exist. Please try again or use different credentials."
                        raise AuthFailed(backend, message)

                    if is_delegation:
                        strategy.session_set("next", DELEGATED_ONBOARDING_NEXT)

                except (OrganizationInvite.DoesNotExist, InviteExpiredException):
                    user = User.objects.create_and_join(
                        organization=domain_instance.organization,
                        email=email,
                        password=None,
                        first_name=full_name,
                        is_email_verified=backend.name not in IDP_SSO_BACKENDS,
                    )
                    logger.info(
                        f"process_social_domain_jit_provisioning_join_complete",
                        domain=domain,
                        user=user.email,
                        organization=domain_instance.organization_id,
                    )

            # Existing user:
            # Auto-join because JIT provisioning is enabled
            # SCIM (if enabled) will update roles/groups after they join
            if not user.organizations.filter(pk=domain_instance.organization_id).exists():
                user.join(organization=domain_instance.organization)
                logger.info(
                    f"process_social_domain_jit_provisioning_join_existing",
                    domain=domain,
                    user=user.email,
                    organization=domain_instance.organization_id,
                    scim_enabled=scim_enabled,
                )

    return user


def _resolve_invite_organization(invite_id: str, *, include_legacy: bool = False) -> Optional[Organization]:
    """Resolve both organization invitations and legacy team signup tokens before the mailbox gate."""
    try:
        # nosemgrep: idor-lookup-without-org (invite UUID from server session serves as auth token)
        invite = OrganizationInvite.objects.select_related("organization").get(id=invite_id)
    except (OrganizationInvite.DoesNotExist, ValidationError):
        if not include_legacy:
            return None
        try:
            return TeamInviteSurrogate(invite_id).organization
        except Team.DoesNotExist:
            return None
    return invite.organization


def clear_unverified_local_credentials(user: User) -> bool:
    """Clear credentials an unverified account never trusted, once the asserted address is proven."""
    if user.is_email_verified:
        return False
    logger.info(f"social_create_user_is_not_new_unverified_clearing_local_credentials")
    user.set_unusable_password()
    WebauthnCredential.objects.filter(user=user).delete()
    user.passkeys_enabled_for_2fa = False
    user.is_email_verified = True
    user.save()
    return True


@partial
def social_create_user(
    strategy: DjangoStrategy,
    details,
    backend,
    request,
    user: Union[User, None] = None,
    *args,
    **kwargs,
):
    posthoganalytics.tag("details", json.dumps(details))
    invite_id = strategy.session_get("invite_id")
    backend_processor = "social_create_user"
    email = details["email"][0] if isinstance(details["email"], list | tuple) else details["email"]
    if backend.name in IDP_SSO_BACKENDS:
        try:
            validate_email(email or "")
        except ValidationError:
            raise AuthFailed(backend, "The identity provider did not assert a valid email address.")
        if backend.name == "oidc":
            # Keep only the subject so paused logins cannot persist provider credentials.
            kwargs["current_partial"].data["kwargs"]["response"] = {"sub": kwargs.get("response", {}).get("sub")}
        if isinstance(started_at := getattr(backend, "authentication_started_at", None), int):
            from posthog.api.authentication import _identity_provider_identity

            identity = _identity_provider_identity(backend, details, kwargs.get("response"))
            if identity is None:
                raise AuthFailed(backend, "Invalid identity provider authentication.")
            identity_key = idp_identity_key(identity.provider, identity.issuer, identity.subject)
            kwargs["idp_authenticated_identity"] = identity_key
            kwargs["current_partial"].data["kwargs"]["idp_authenticated_identity"] = identity_key
            kwargs["idp_authenticated_at"] = started_at
            kwargs["current_partial"].data["kwargs"]["idp_authenticated_at"] = started_at
            if backend.name == "saml":
                kwargs["saml_browser_verified"] = getattr(backend, "browser_verified", False) is True
                kwargs["current_partial"].data["kwargs"]["saml_browser_verified"] = kwargs["saml_browser_verified"]
    full_name = (
        details.get("fullname")
        or f"{details.get('first_name') or ''} {details.get('last_name') or ''}".strip()
        or details.get("username")
    )

    # Handle SAML invites (idp_name is the IdP config's relay state)
    saml_relay_state = kwargs.get("response", {}).get("idp_name")
    if not invite_id and saml_relay_state:
        invite = lookup_invite_for_saml(email, saml_relay_state)
        invite_id = invite.id if invite else None

    # Domain enforcement: refuse blocked members — blocked admins still get a gated session.
    # Joins (below) stay blocked for everyone.
    if user and not resolve_login_organization(user):
        logger.warning("social_create_user_blocked_domain_enforcement", user_id=user.pk)
        return redirect("/login?error_code=verified_domain_required")

    invite_organization = (
        _resolve_invite_organization(invite_id, include_legacy=backend.name in IDP_SSO_BACKENDS) if invite_id else None
    )
    enforcement_email = user.email if user else email
    if (
        invite_organization is not None
        and enforcement_email
        and OrganizationDomain.objects.is_email_blocked_by_domain_enforcement(enforcement_email, invite_organization)
    ):
        logger.warning(
            "social_create_user_blocked_domain_enforcement",
            organization=str(invite_organization.id),
        )
        return redirect("/login?error_code=verified_domain_required")

    if user is None and (not email or not full_name):
        missing_attr = "email" if not email else "name"
        posthoganalytics.tag("email", email)
        posthoganalytics.tag("name", full_name)
        raise ValidationError(
            {missing_attr: "This field is required and was not provided by the IdP."},
            code="required",
        )

    if backend.name in IDP_SSO_BACKENDS:
        from posthog.api.authentication import social_require_idp_email_verification

        if user is None:
            jit_domain = OrganizationDomain.objects.get_verified_for_email_address(email)
            if not invite_id and jit_domain is not None and jit_domain.jit_provisioning_enabled:
                pending_invite = _pending_domain_invite(email, jit_domain)
                if pending_invite is not None:
                    invite_id = str(pending_invite.pk)
                    strategy.session_set("invite_id", invite_id)
            if invite_organization is not None or (jit_domain is not None and jit_domain.jit_provisioning_enabled):
                _refuse_blocked_sso_join(strategy, backend, email, None)
                user = strategy.create_user(email=email, first_name=full_name, password=None, is_email_verified=False)
                kwargs["idp_new_user_id"] = user.pk
                kwargs["current_partial"].data["kwargs"]["idp_new_user_id"] = user.pk
        if user is not None:
            kwargs["current_partial"].data["kwargs"]["user"] = user.pk
            verification = social_require_idp_email_verification(
                strategy=strategy, backend=backend, user=user, details=details, **kwargs
            )
            if verification is not None:
                return verification

    if user and kwargs.get("idp_new_user_id") != user.pk:
        # If the user is already authenticated, we're looking for outstanding invites for them
        # on the organization domain or if JIT provisioning is enabled, we'll provision them.
        logger.info(f"social_create_user_is_not_new")

        if backend.name not in IDP_SSO_BACKENDS:
            # A SAML or OIDC login clears these only once the emailed code proves the address.
            clear_unverified_local_credentials(user)

        if invite_id:
            process_social_invite_signup(strategy, invite_id, user.email, user.first_name, user, backend=backend)
        else:
            process_social_domain_jit_provisioning_signup(strategy, user.email, user.first_name, user, backend=backend)

        return {"is_new": False, "user": user}

    strategy.session_set("user_name", full_name)
    strategy.session_set("backend", backend.name)
    from_invite = False

    # If we get here then it's a new user. We'll check for outstanding invites for them
    # on the organization domain or if JIT provisioning is enabled, we'll provision them.
    # And fallback to a form where they can create an organization.
    logger.info(f"social_create_user", full_name_len=len(full_name), email_len=len(email))

    if invite_id:
        from_invite = True
        user = process_social_invite_signup(strategy, invite_id, email, full_name, user=user, backend=backend)
        if user is None:
            return redirect("/login?error_code=invalid_invite")

    else:
        # JIT Provisioning?
        user = process_social_domain_jit_provisioning_signup(strategy, email, full_name, user=user, backend=backend)
        logger.info(
            f"social_create_user_jit_user",
            full_name_len=len(full_name),
            email_len=len(email),
            user=user.id if user else None,
        )
        if user:
            backend_processor = "domain_whitelist"  # This is actually `jit_provisioning` (name kept for backwards-compatibility purposes)
            from_invite = True  # jit_provisioning means they're definitely not organization_first_user

        if not user:
            logger.info(
                f"social_create_user_jit_failed",
                full_name_len=len(full_name),
                email_len=len(email),
            )

            if not get_can_create_org(request.user):
                if email and OrganizationDomain.objects.get_verified_for_email_address(email):
                    # There's a claimed and verified domain for the user's email address domain, but JIT provisioning is not enabled. To avoid confusion
                    # don't let the user create a new org (very likely they won't want this) and show an appropriate error response.
                    return redirect("/login?error_code=jit_not_enabled")
                else:
                    return redirect("/login?error_code=no_new_organizations")
            strategy.session_set("email", email)
            organization_name = strategy.session_get("organization_name")
            # The person creates a new organization next, so no existing project is theirs to open
            next_url = next_url_unless_other_project(strategy.session_get("next"), None)

            query_params = {
                "organization_name": organization_name or "",
                "first_name": full_name or "",
                "email": email or "",
                "next": next_url or "",
            }
            query_params_string = urlencode(query_params)
            logger.info(
                "social_create_user_confirm_organization",
                full_name_len=len(full_name),
                email_len=len(email),
            )

            return redirect(f"/organization/confirm-creation?{query_params_string}")

    oauth_connection = read_pending_oauth_connection(request)
    # A delegated invitee is the teammate asked to run onboarding, so they keep it.
    is_delegated_invitee = strategy.session_get("next") == DELEGATED_ONBOARDING_NEXT
    if oauth_connection is not None and user.organization is not None and not is_delegated_invitee:
        apply_pending_connection_onboarding_skip(user, user.organization, oauth_connection)

    report_user_signed_up(
        user,
        is_instance_first_user=User.objects.count() == 1,
        is_organization_first_user=not from_invite,
        new_onboarding_enabled=False,
        backend_processor=backend_processor,
        social_provider=backend.name,
        user_analytics_metadata=user.get_analytics_metadata(),
        org_analytics_metadata=user.organization.get_analytics_metadata() if user.organization else None,
        referral_source="social signup - no info",
        oauth_connection=oauth_connection,
    )

    return {"is_new": True, "user": user}
