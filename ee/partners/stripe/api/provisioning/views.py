"""Stripe Projects provisioning endpoints (APP 0.1d provider surface).

Mounted under ``/api/partners/stripe/``. Stripe is the only accepted caller:
every request is authenticated with the global ``Stripe-Signature`` HMAC, and
resource endpoints additionally require a bearer token issued to the Stripe
Projects OAuth app (the token endpoint accepts PKCE in place of the HMAC).

Check order is part of the observable wire behavior (which error a request
with several problems gets). Endpoints whose checks are uniform - signature
then API-Version before the handler - inherit them from
:class:`SignatureCheckedMixin` so a new endpoint cannot ship without them.
``account_requests`` and ``oauth/token`` interleave their checks with body
parsing (body errors before the signature requirement; PKCE accepted in place
of the HMAC), so those two run every check explicitly in the handler.
"""

from __future__ import annotations

import re
import math
import uuid
import base64
import hashlib
import secrets
from datetime import datetime, timedelta
from typing import Any, ClassVar, cast

from django.db import transaction
from django.utils import timezone

from drf_spectacular.utils import extend_schema
from rest_framework.authentication import BaseAuthentication
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.views import APIView

from posthog.caching.signed_provisioning_records import (
    ProvisioningRecordType,
    get_signed_record,
    require_signing_key,
    set_signed_record,
)
from posthog.exceptions_capture import capture_exception
from posthog.helpers.email_utils import EmailLookupHandler
from posthog.models.oauth import OAuthAccessToken, OAuthRefreshToken, lock_oauth_connection, oauth_connection_family
from posthog.models.team.team import Team
from posthog.models.team.team_provisioning_config import TeamProvisioningConfig
from posthog.models.user import User
from posthog.models.utils import generate_random_oauth_access_token, generate_random_oauth_refresh_token
from posthog.utils import get_instance_region

from ee.partners.stripe.api.provisioning import AUTH_CODE_CACHE_PREFIX, DEEP_LINK_CACHE_PREFIX
from ee.partners.stripe.api.provisioning.analytics import capture_provisioning_event
from ee.partners.stripe.api.provisioning.authentication import (
    StripeBearerAuthentication,
    StripeRevokingBearerAuthentication,
)
from ee.partners.stripe.api.provisioning.billing import try_activate_billing_with_spt
from ee.partners.stripe.api.provisioning.constants import (
    ACCESS_TOKEN_EXPIRY_SECONDS,
    ANALYTICS_SERVICE_ID,
    DEEP_LINK_TTL_SECONDS,
    PAY_AS_YOU_GO_SERVICE_ID,
    STRIPE_CONTRACTED_SCOPES,
    SUPPORTED_VERSIONS,
    is_well_formed_token,
    provisioning_cache,
)
from ee.partners.stripe.api.provisioning.core import (
    ProjectIdCollisionError,
    StripeOAuthAppMissingError,
    base_team_id_from_scope,
    compute_partner_scoped_teams,
    delete_provisioned_pats,
    get_available_teams_for_user,
    get_oauth_app_for_code,
    get_provisioning_service_id,
    handle_existing_user,
    handle_new_user,
    is_safe_deep_link_path,
    is_stripe_oauth_app,
    lock_application,
    lock_partner_connections_for_team,
    login_policy_refusal_reason,
    maybe_create_provisioned_pat,
    region_to_host,
    remove_team_from_token_scopes,
    resolve_or_create_project_team,
    set_provisioning_service_id,
    user_can_access_team,
)
from ee.partners.stripe.api.provisioning.exceptions import Envelope, PreRenderedError, SpecError, render_spec_error
from ee.partners.stripe.api.provisioning.region_proxy import RegionProxyMixin
from ee.partners.stripe.api.provisioning.serializers import (
    AccountRequestSerializer,
    DeepLinkSerializer,
    ResourceCreateSerializer,
    RotateCredentialsSerializer,
    UpdateServiceSerializer,
    first_error_message,
)
from ee.partners.stripe.api.provisioning.services_catalog import get_services
from ee.partners.stripe.api.provisioning.signature import verify_api_version, verify_stripe_signature
from ee.partners.stripe.api.provisioning.throttling import (
    AccountRequestsThrottle,
    ResourceCreatesThrottle,
    TokenExchangesThrottle,
    enforce_stripe_rate_limit,
)

_CODE_CHALLENGE_RE = re.compile(r"[A-Za-z0-9_\-]+")


class StripeProvisioningAPIView(RegionProxyMixin, APIView):
    """Base for every endpoint in this namespace.

    Unauthenticated by default; errors raised as :class:`SpecError` render in
    the view's spec envelope.
    """

    authentication_classes: list[type[BaseAuthentication]] = []
    permission_classes: list = []
    spec_envelope: ClassVar[Envelope] = "flat"
    # Rate-limit errors keep one shape per endpoint whichever throttle refuses,
    # so a global throttle can't answer a bucket rejection in another envelope.
    # The token endpoint keeps the typed shape here, not its own oauth one.
    rate_limit_envelope: ClassVar[Envelope] = "typed"

    def check_throttles(self, request: Request) -> None:
        """Reject in the endpoint's rate-limit envelope: DRF's default
        ``{"detail": ...}`` shape is not part of this namespace's wire contract
        and must not leak out of it, whichever throttle refuses. Consults every throttle and keeps
        the longest wait, mirroring DRF's own ``check_throttles`` so
        ``Retry-After`` is the real time until the request would be allowed,
        not the first refusing throttle's shorter window."""
        durations: list[float | None] = []
        for throttle in self.get_throttles():
            if not throttle.allow_request(request, self):
                durations.append(throttle.wait())
        if not durations:
            return
        wait = max((d for d in durations if d is not None), default=None)
        raise SpecError(
            "rate_limited",
            "Rate limit exceeded. Try again later.",
            status=429,
            envelope=self.rate_limit_envelope,
            retry_after=math.ceil(wait) if wait else None,
        )

    def handle_exception(self, exc: Exception) -> Response:
        if isinstance(exc, PreRenderedError):
            return exc.response
        if isinstance(exc, SpecError):
            return render_spec_error(exc, self.spec_envelope)
        return super().handle_exception(exc)


class SignatureCheckedMixin:
    """Runs the spec's mandatory Stripe-Signature and API-Version checks as
    part of the request flow (after authentication, before the handler), so
    every endpoint built on it is signed-only by construction. A bearer alone
    is never sufficient: a stolen token without the signing secret cannot mint
    keys or read credentials."""

    def initial(self, request: Request, *args: Any, **kwargs: Any) -> None:
        super().initial(request, *args, **kwargs)  # type: ignore[misc]
        if error := verify_stripe_signature(request):
            raise PreRenderedError(error)
        if error := verify_api_version(request):
            raise PreRenderedError(error)


# ---------------------------------------------------------------------------
# GET /provisioning/health - liveness probe, returns supported protocol versions
# ---------------------------------------------------------------------------


class HealthView(SignatureCheckedMixin, StripeProvisioningAPIView):
    @extend_schema(exclude=True)
    def get(self, request: Request) -> Response:
        return Response({"supported_versions": SUPPORTED_VERSIONS, "status": "ok"})


# ---------------------------------------------------------------------------
# GET /provisioning/services - returns the catalog of provisionable services
# ---------------------------------------------------------------------------


class ServicesView(SignatureCheckedMixin, StripeProvisioningAPIView):
    @extend_schema(exclude=True)
    def get(self, request: Request) -> Response:
        return Response({"data": get_services()})


# ---------------------------------------------------------------------------
# POST /provisioning/account_requests - onboard a new or existing user and
# return an auth code
# ---------------------------------------------------------------------------


class AccountRequestsView(StripeProvisioningAPIView):
    spec_envelope = "typed"
    region_proxy_strategy = "body_region"

    @extend_schema(exclude=True)
    def post(self, request: Request) -> Response:
        # The auth code minted at the end needs the key, so refuse before an account is created.
        require_signing_key()

        if error := verify_api_version(request):
            return error

        serializer = AccountRequestSerializer(data=request.data)
        if not serializer.is_valid():
            raise SpecError("invalid_request", first_error_message(serializer.errors))
        data = serializer.validated_data

        request_id = data["id"]
        email = data["email"]
        scopes = data["scopes"]
        configuration = data["configuration"]
        orchestrator = data["orchestrator"]

        # Partner account ID: generic field, with the Stripe-nested form preferred
        orchestrator_type = orchestrator.get("type", "")
        if orchestrator_type == "stripe":
            stripe_info = orchestrator.get("stripe") or {}
            partner_account_id = stripe_info.get("account", "")
        else:
            partner_account_id = orchestrator.get("account", "")

        if not request.headers.get("stripe-signature"):
            raise SpecError("unauthorized", "Authentication required", status=401)
        if error := verify_stripe_signature(request):
            return error

        if not partner_account_id:
            capture_provisioning_event("account_request", "error", error_code="missing_stripe_account")
            raise SpecError("invalid_request", "orchestrator.stripe.account is required")

        enforce_stripe_rate_limit(AccountRequestsThrottle, request, self)

        code_challenge = data["code_challenge"]
        code_challenge_method = data["code_challenge_method"]
        if code_challenge and code_challenge_method != "S256":
            raise SpecError("invalid_request", "Only S256 code_challenge_method is supported")
        if code_challenge and (
            len(code_challenge) < 43 or len(code_challenge) > 128 or not _CODE_CHALLENGE_RE.fullmatch(code_challenge)
        ):
            raise SpecError("invalid_request", "code_challenge must be 43-128 characters using base64url charset")

        region = (configuration.get("region") or "US").upper()

        requested_team_id = configuration.get("team_id")
        if requested_team_id is not None:
            try:
                requested_team_id = int(requested_team_id)
            except (ValueError, TypeError):
                raise SpecError("invalid_request", "configuration.team_id must be an integer", request_id=request_id)

        existing_user = EmailLookupHandler.get_user_by_email(email, is_active=None)

        if existing_user:
            return Response(
                handle_existing_user(
                    request_id,
                    existing_user,
                    email,
                    scopes,
                    partner_account_id,
                    region,
                    requested_team_id,
                    code_challenge,
                    code_challenge_method,
                    data["kyc_email_verified"],
                )
            )

        return Response(
            handle_new_user(
                request_id,
                data,
                email,
                scopes,
                partner_account_id,
                region,
                code_challenge,
                code_challenge_method,
            )
        )


# ---------------------------------------------------------------------------
# POST /oauth/token - exchange auth codes or refresh tokens for access tokens
# ---------------------------------------------------------------------------


def _refuse_token_for_login_policy(user: User, grant_type: str) -> None:
    refusal_reason = login_policy_refusal_reason(user)
    if refusal_reason is not None:
        capture_provisioning_event("token_exchange", refusal_reason.value, grant_type=grant_type)
        raise SpecError("invalid_grant", "This account must sign in to PostHog; re-authorize.")


class OAuthTokenView(StripeProvisioningAPIView):
    spec_envelope = "oauth"
    region_proxy_strategy = "token_lookup"

    @extend_schema(exclude=True)
    def post(self, request: Request) -> Response:
        grant_type = request.data.get("grant_type", "")

        if grant_type == "authorization_code":
            return self._exchange_authorization_code(request)
        elif grant_type == "refresh_token":
            return self._exchange_refresh_token(request)

        capture_provisioning_event("token_exchange", "unsupported_grant_type", grant_type=grant_type)
        raise SpecError("unsupported_grant_type", f"Unsupported grant_type: {grant_type}")

    def _exchange_authorization_code(self, request: Request) -> Response:
        code = request.data.get("code", "")
        if not code:
            capture_provisioning_event("token_exchange", "missing_code", grant_type="authorization_code")
            raise SpecError("invalid_request", "code is required")
        if not is_well_formed_token(code):
            capture_provisioning_event("token_exchange", "invalid_code", grant_type="authorization_code")
            raise SpecError("invalid_grant", "Invalid or expired authorization code")

        cache_key = f"{AUTH_CODE_CACHE_PREFIX}{code}"
        code_data = get_signed_record(provisioning_cache, ProvisioningRecordType.STRIPE_AUTH_CODE, cache_key)
        if code_data is None:
            capture_provisioning_event("token_exchange", "invalid_code", grant_type="authorization_code")
            raise SpecError("invalid_grant", "Invalid or expired authorization code")

        # Auth check: PKCE codes require code_verifier, non-PKCE codes require HMAC.
        # All verification happens BEFORE cache.delete so a failed attempt doesn't consume the code.
        stored_challenge = code_data.get("code_challenge", "")
        has_hmac = bool(request.headers.get("stripe-signature"))
        if stored_challenge:
            code_verifier = request.data.get("code_verifier", "")
            if not code_verifier:
                capture_provisioning_event("token_exchange", "missing_code_verifier", grant_type="authorization_code")
                raise SpecError("invalid_request", "code_verifier is required for PKCE", status=401)
            computed = (
                base64.urlsafe_b64encode(hashlib.sha256(code_verifier.encode("ascii")).digest())
                .rstrip(b"=")
                .decode("ascii")
            )
            if computed != stored_challenge:
                capture_provisioning_event("token_exchange", "pkce_mismatch", grant_type="authorization_code")
                raise SpecError("invalid_grant", "PKCE code_verifier does not match")
        elif not has_hmac:
            capture_provisioning_event("token_exchange", "missing_signature", grant_type="authorization_code")
            raise SpecError("invalid_request", "Authentication required", status=401)
        else:
            if error := verify_stripe_signature(request):
                return error

        # Consume the code before rate limiting so a leaked auth code can't be replayed
        # to burn the bucket. Auth codes are single-use by spec, so the tradeoff
        # (rate-limited client loses the code) is acceptable - clients can
        # re-initiate the OAuth flow if rate-limited. Two concurrent requests can both read
        # the code, so only the one whose delete removes the key may mint tokens.
        if not provisioning_cache.delete(cache_key):
            capture_provisioning_event("token_exchange", "code_already_redeemed", grant_type="authorization_code")
            raise SpecError("invalid_grant", "Invalid or expired authorization code")

        enforce_stripe_rate_limit(TokenExchangesThrottle, request, self)

        user_id = code_data["user_id"]
        team_id = code_data["team_id"]
        scopes = code_data.get("scopes", [])

        try:
            user = User.objects.get(id=user_id)
        except User.DoesNotExist:
            capture_provisioning_event("token_exchange", "user_not_found", grant_type="authorization_code")
            raise SpecError("invalid_grant", "User not found")
        # The account may have enrolled 2FA or come under SSO while the code waited.
        _refuse_token_for_login_policy(user, "authorization_code")

        try:
            oauth_app = get_oauth_app_for_code(code_data)
        except StripeOAuthAppMissingError:
            capture_provisioning_event("token_exchange", "oauth_app_missing", grant_type="authorization_code")
            raise SpecError("server_error", "OAuth application is not configured", status=500)

        # Stripe-only namespace: a consent-flow code bound to another partner's
        # app is not redeemable here and must use that partner's own surface.
        if not is_stripe_oauth_app(oauth_app):
            capture_provisioning_event("token_exchange", "non_stripe_app", grant_type="authorization_code")
            raise SpecError("invalid_grant", "Authorization code was not issued for the Stripe Projects app")

        # Lock the app row before reading the revoke stamp and minting, so this serializes
        # with revoke_application_sessions (see lock_application). Provisioning auth codes
        # live in the cache, not OAuthGrant, so the revoke's sweep can't reach them - the
        # `issued_at` carried on the code is what a revoke is checked against. Codes minted
        # without the field fail closed (they expire in AUTH_CODE_TTL_SECONDS and the
        # client can re-run the flow).
        with transaction.atomic():
            locked_app = lock_application(oauth_app.pk) if oauth_app else None
            sessions_revoked_at = locked_app.sessions_revoked_at if locked_app else None
            if sessions_revoked_at is not None:
                issued_at_raw = code_data.get("issued_at")
                issued_at = datetime.fromisoformat(issued_at_raw) if issued_at_raw else None
                if issued_at is None or issued_at < sessions_revoked_at:
                    capture_provisioning_event("token_exchange", "sessions_revoked", grant_type="authorization_code")
                    raise SpecError("invalid_grant", "Application sessions were revoked; re-authorize.")

            # No scope ceiling in this namespace: Stripe is trusted with full
            # access, so it receives exactly the scopes it requested (falling back
            # to the default Stripe set when none were requested).
            requested_scopes = scopes if scopes else list(STRIPE_CONTRACTED_SCOPES)
            scope_str = " ".join(requested_scopes)

            token_expiry = ACCESS_TOKEN_EXPIRY_SECONDS

            scoped_teams = compute_partner_scoped_teams(oauth_app, user, team_id)
            # A partner token carries its restriction in scoped_teams alone, and the standard
            # OAuth permission check treats an empty scoped_teams as unrestricted (permissions.py).
            # compute_partner_scoped_teams returns [] exactly when the base team is gone or the
            # user lost access, so minting here would hand out a project-unrestricted bearer.
            # Fail closed and force re-authorization.
            if not scoped_teams:
                capture_provisioning_event("token_exchange", "no_accessible_teams", grant_type="authorization_code")
                raise SpecError("invalid_grant", "No accessible teams for this authorization; re-authorize.")

            access_token_value = generate_random_oauth_access_token(None)
            access_token = OAuthAccessToken.objects.create(
                application=oauth_app,
                token=access_token_value,
                user=user,
                expires=timezone.now() + timedelta(seconds=token_expiry),
                scope=scope_str,
                scoped_teams=scoped_teams,
            )

            refresh_token_value = generate_random_oauth_refresh_token(None)
            OAuthRefreshToken.objects.create(
                application=oauth_app,
                token=refresh_token_value,
                user=user,
                access_token=access_token,
                scoped_teams=scoped_teams,
                token_family=uuid.uuid4(),
            )

        account_id = str(code_data.get("org_id", ""))

        available_teams = get_available_teams_for_user(user)

        capture_provisioning_event(
            "token_exchange",
            "success",
            partner=oauth_app,
            grant_type="authorization_code",
            team_id=team_id,
            user_id=user.id,
            granted_team_count=len(scoped_teams),
        )

        return Response(
            {
                "token_type": "bearer",
                "access_token": access_token_value,
                "refresh_token": refresh_token_value,
                "expires_in": token_expiry,
                "account": {
                    "id": account_id,
                    "payment_credentials": "orchestrator",
                    "available_teams": available_teams,
                },
            }
        )

    def _exchange_refresh_token(self, request: Request) -> Response:
        refresh_token_value = request.data.get("refresh_token", "")
        if not refresh_token_value:
            capture_provisioning_event("token_exchange", "missing_refresh_token", grant_type="refresh_token")
            raise SpecError("invalid_request", "refresh_token is required")

        # Re-read the refresh token under the connection lock (taken by revoke_oauth_session and by
        # the Stripe integration disconnect) and the app row lock (taken by
        # revoke_application_sessions), so the rotate-and-mint serializes with every revoke: either
        # our new tokens land before the revoke's sweep, or the revoke committed first and we see
        # the token gone or revoked (or the stamp) and reject. Looking the owner up first, without
        # locking the token row, keeps the order connection, then app, then token, which
        # lock_oauth_connection requires.
        with transaction.atomic():
            token_owner = (
                OAuthRefreshToken.objects.filter(token=refresh_token_value, revoked__isnull=True)
                .values_list("application_id", "user_id")
                .first()
            )
            application_id, user_id = token_owner if token_owner else (None, None)

            if application_id and user_id:
                lock_oauth_connection(user_id=user_id, application_id=application_id)
            locked_app = lock_application(application_id) if application_id else None
            old_refresh = (
                OAuthRefreshToken.objects.select_related("user", "access_token")
                .filter(token=refresh_token_value, revoked__isnull=True)
                .first()
            )
            if old_refresh is None:
                capture_provisioning_event("token_exchange", "invalid_refresh_token", grant_type="refresh_token")
                raise SpecError("invalid_grant", "Invalid or revoked refresh token")

            oauth_app = locked_app

            # Stripe-only namespace: refresh tokens minted for any other
            # application (or with no application) are not rotatable here.
            # Checked before any token row is mutated.
            if oauth_app is None or not is_stripe_oauth_app(oauth_app):
                capture_provisioning_event("token_exchange", "non_stripe_app", grant_type="refresh_token")
                raise SpecError("invalid_grant", "Refresh token was not issued for the Stripe Projects app")
            user = old_refresh.user
            old_scoped_teams = old_refresh.scoped_teams or []
            # base_team_id at refresh must be the consent team. compute_partner_scoped_teams
            # keeps base_team_id unconditionally but keeps other teams only when they have a
            # TeamProvisioningConfig for this app, so any other base silently drops an
            # unattributed consent team from the refreshed scope. An empty prior scope yields
            # zero, so the helper short-circuits without claiming a team.
            base_team_id = base_team_id_from_scope(oauth_app, old_scoped_teams)

            # Deactivation drops the user's login sessions but leaves their OAuth tokens
            # intact, and the team check below answers only about membership and roles, so a
            # deactivated user still passes it. Without this gate the partner rotates into a
            # fresh token pair for as long as it keeps refreshing. Checked before any token
            # row is mutated, like the other fail-closed gates here.
            if not user.is_active:
                capture_provisioning_event("token_exchange", "user_inactive", grant_type="refresh_token")
                raise SpecError("invalid_grant", "User is not active; re-authorize.")
            # The account may have enrolled 2FA or come under SSO after it was linked.
            _refuse_token_for_login_policy(user, "refresh_token")

            scoped_teams = compute_partner_scoped_teams(oauth_app, user, base_team_id)
            # Same fail-closed rule as issuance: an empty scoped_teams is unrestricted under the
            # standard permission check, so a refresh whose base team vanished or whose access was
            # revoked must re-authorize rather than rotate into a project-unrestricted token.
            # Checked before any token row is mutated so a rejected refresh never revokes the
            # caller's only token.
            if not scoped_teams:
                capture_provisioning_event("token_exchange", "no_accessible_teams", grant_type="refresh_token")
                raise SpecError("invalid_grant", "No accessible teams for this token; re-authorize.")
            old_scope = (
                old_refresh.access_token.scope if old_refresh.access_token else " ".join(STRIPE_CONTRACTED_SCOPES)
            )

            sessions_revoked_at = locked_app.sessions_revoked_at if locked_app else None
            if sessions_revoked_at is not None and old_refresh.created < sessions_revoked_at:
                capture_provisioning_event("token_exchange", "sessions_revoked", grant_type="refresh_token")
                raise SpecError("invalid_grant", "Application sessions were revoked; re-authorize.")

            # No scope ceiling in this namespace: carry the prior token's scopes
            # forward unchanged.
            new_scope = old_scope

            enforce_stripe_rate_limit(TokenExchangesThrottle, request, self)

            old_access = old_refresh.access_token
            old_refresh.access_token = None
            old_refresh.revoked = timezone.now()
            old_refresh.save(update_fields=["access_token", "revoked"])

            if old_access:
                old_access.delete()

            token_expiry = ACCESS_TOKEN_EXPIRY_SECONDS

            new_access_value = generate_random_oauth_access_token(None)
            new_access = OAuthAccessToken.objects.create(
                application=oauth_app,
                token=new_access_value,
                user=user,
                expires=timezone.now() + timedelta(seconds=token_expiry),
                scope=new_scope,
                scoped_teams=scoped_teams,
            )

            new_refresh_value = generate_random_oauth_refresh_token(None)
            OAuthRefreshToken.objects.create(
                application=oauth_app,
                token=new_refresh_value,
                user=user,
                access_token=new_access,
                scoped_teams=scoped_teams,
                token_family=old_refresh.token_family,
            )

        capture_provisioning_event(
            "token_exchange",
            "success",
            partner=oauth_app,
            grant_type="refresh_token",
            team_id=base_team_id,
            user_id=user.id if user else None,
            granted_team_count=len(scoped_teams),
        )

        return Response(
            {
                "token_type": "bearer",
                "access_token": new_access_value,
                "refresh_token": new_refresh_value,
                "expires_in": token_expiry,
            }
        )


# ---------------------------------------------------------------------------
# Resource endpoints - bearer-authenticated, status envelope
# ---------------------------------------------------------------------------


class StripeResourceAPIView(SignatureCheckedMixin, StripeProvisioningAPIView):
    spec_envelope = "status"
    rate_limit_envelope: ClassVar[Envelope] = "status"
    region_proxy_strategy = "bearer_lookup"
    authentication_classes = [StripeBearerAuthentication]

    def parse_resource_team_id(self, resource_id: str, access_token: OAuthAccessToken) -> int:
        try:
            team_id = int(resource_id)
        except (ValueError, TypeError):
            raise SpecError("invalid_resource_id", "Invalid resource ID", resource_id=resource_id)

        if team_id not in (access_token.scoped_teams or []):
            raise SpecError("forbidden", "Resource not accessible with this token", resource_id=resource_id, status=403)

        # A team that no longer exists has no access left to re-check; `get_team` decides what
        # a missing team means for each endpoint.
        team = Team.objects.select_related("organization").filter(id=team_id).first()
        if team is not None:
            self.assert_team_access(team, access_token, resource_id=resource_id)
        return team_id

    def assert_team_access(self, team: Team, access_token: OAuthAccessToken, *, resource_id: str = "") -> None:
        """Re-check that the token's user can still reach the team.

        Every bearer endpoint that acts on a team calls this, whether it found the team through
        the request's resource id or through the token's own scope. `scoped_teams` is a snapshot
        taken when the token was minted, and tokens here last a year, so it outlives the access
        it records by a long way. Re-running the check the scope was built from (see
        `compute_partner_scoped_teams`) makes an org removal or an access-control change apply
        to the next request instead of waiting for a refresh.
        """
        if access_token.user is None or not user_can_access_team(access_token.user, team):
            raise SpecError("forbidden", "Resource not accessible with this token", resource_id=resource_id, status=403)

    def get_team(self, team_id: int, resource_id: str) -> Team:
        try:
            return Team.objects.get(id=team_id)
        except Team.DoesNotExist:
            raise SpecError("not_found", "Resource not found", resource_id=resource_id, status=404)


class ResourcesCreateView(StripeResourceAPIView):
    @extend_schema(exclude=True)
    def post(self, request: Request) -> Response:
        user = cast(User, request.user)
        access_token = cast(OAuthAccessToken, request.auth)

        app = access_token.application
        enforce_stripe_rate_limit(
            ResourceCreatesThrottle,
            request,
            self,
            message="Rate limit exceeded. Try again later.",
            envelope="status",
        )

        serializer = ResourceCreateSerializer(data=request.data, context={"application": app})
        if not serializer.is_valid():
            raise SpecError("invalid_request", first_error_message(serializer.errors))
        data = serializer.validated_data

        service_id = data["service_id"]
        label_prefix = data["label_prefix"]

        scoped_teams = access_token.scoped_teams or []
        if not scoped_teams:
            capture_provisioning_event("resource_created", "error", partner=app, error_code="no_team")
            raise SpecError("no_team", "No team associated with this token")

        project_id = data["project_id"]
        configuration = data["configuration"]

        if project_id:
            try:
                team, scoped_teams = resolve_or_create_project_team(
                    project_id, scoped_teams, user, configuration, access_token, data["payment_credentials"]
                )
            except ProjectIdCollisionError:
                capture_provisioning_event(
                    "resource_created", "error", partner=app, error_code="project_id_conflict", project_id=project_id
                )
                raise SpecError("project_id_conflict", "Project ID already linked to another organization", status=409)
            if team is None:
                capture_provisioning_event(
                    "resource_created", "error", partner=app, error_code="not_found", project_id=project_id
                )
                raise SpecError("not_found", "Resource not found", status=404)
        else:
            team_id = scoped_teams[0]
            try:
                team = Team.objects.get(id=team_id)
            except Team.DoesNotExist:
                capture_provisioning_event(
                    "resource_created", "error", partner=app, error_code="team_not_found", team_id=team_id
                )
                raise SpecError("team_not_found", "Team not found", resource_id=str(team_id), status=404)
            # The project_id branch above re-checks access inside resolve_or_create_project_team;
            # this branch takes the team straight off the token's scope, so it checks here.
            self.assert_team_access(team, access_token, resource_id=str(team_id))

        # TODO: latent bug - this runs on every call, so a repeated create for
        # an existing team overwrites its service_id (not idempotent), and the
        # write lands before the billing checks below.
        resolved_service_id = service_id or ANALYTICS_SERVICE_ID
        set_provisioning_service_id(team, resolved_service_id)

        # TODO: latent bug - the team, provisioning config, and token scopes
        # are already persisted; a billing failure below returns an error to
        # the orchestrator while leaving a usable, unbilled project behind.
        billing_result = try_activate_billing_with_spt(data["payment_credentials"], team, user)
        has_spt = billing_result is not None
        if billing_result is False:
            capture_provisioning_event(
                "resource_created",
                "error",
                partner=app,
                error_code="requires_payment_credentials",
                service_id=resolved_service_id,
                team_id=team.id,
                has_spt=has_spt,
            )
            # TODO: update_service reports this same billing failure as
            # billing_activation_failed; the two codes should converge.
            raise SpecError("requires_payment_credentials", "Billing activation failed", resource_id=str(team.id))

        if resolved_service_id == PAY_AS_YOU_GO_SERVICE_ID and billing_result is None:
            capture_provisioning_event(
                "resource_created",
                "error",
                partner=app,
                error_code="requires_payment_credentials",
                service_id=resolved_service_id,
                team_id=team.id,
            )
            raise SpecError("requires_payment_credentials", "Payment credentials required for paid plan")

        region = get_instance_region() or "US"
        host = region_to_host(region)

        capture_provisioning_event(
            "resource_created",
            "success",
            partner=app,
            service_id=resolved_service_id,
            team_id=team.id,
            has_spt=has_spt,
            billing_result=str(billing_result),
        )

        access_configuration: dict[str, str] = {
            "api_key": team.api_token,
            "host": host,
        }
        if personal_api_key := maybe_create_provisioned_pat(
            user,
            team,
            access_token.application,
            access_token.scope,
            label_prefix=label_prefix,
            access_token=access_token,
        ):
            access_configuration["personal_api_key"] = personal_api_key

        return Response(
            {
                "status": "complete",
                "id": str(team.id),
                "service_id": resolved_service_id,
                "complete": {
                    "access_configuration": access_configuration,
                },
            }
        )


class ResourceDetailView(StripeResourceAPIView):
    @extend_schema(exclude=True)
    def get(self, request: Request, resource_id: str) -> Response:
        access_token = cast(OAuthAccessToken, request.auth)

        # TODO: latent gap - unlike update_service/remove there is no
        # cross-application ownership check on TeamProvisioningConfig, so a
        # token whose scope includes a team provisioned by another application
        # can still read its credentials.
        team_id = self.parse_resource_team_id(resource_id, access_token)
        team = self.get_team(team_id, resource_id)

        service_id = get_provisioning_service_id(team)
        region = get_instance_region() or "US"
        host = region_to_host(region)

        return Response(
            {
                "status": "complete",
                "id": resource_id,
                "service_id": service_id,
                "complete": {
                    "access_configuration": {
                        "api_key": team.api_token,
                        "host": host,
                    },
                },
            }
        )


class RotateCredentialsView(StripeResourceAPIView):
    @extend_schema(exclude=True)
    def post(self, request: Request, resource_id: str) -> Response:
        user = cast(User, request.user)
        access_token = cast(OAuthAccessToken, request.auth)

        serializer = RotateCredentialsSerializer(data=request.data, context={"resource_id": resource_id})
        if not serializer.is_valid():
            raise SpecError("invalid_request", first_error_message(serializer.errors), resource_id=resource_id)
        label_prefix = serializer.validated_data["label_prefix"]

        # TODO: latent gap - unlike update_service/remove there is no
        # cross-application ownership check on TeamProvisioningConfig, so a
        # token whose scope includes a team provisioned by another application
        # can rotate its credentials.
        team_id = self.parse_resource_team_id(resource_id, access_token)
        team = self.get_team(team_id, resource_id)

        try:
            # The bearer flow resolves the token outside DRF's session machinery,
            # so read impersonation off the token directly.
            team.reset_token_and_save(user=user, is_impersonated_session=access_token.impersonated_by_id is not None)
        except Exception:
            capture_exception(additional_properties={"team_id": team_id})
            capture_provisioning_event("credential_rotation", "failed", team_id=team_id)
            raise SpecError(
                "credential_rotation_failed", "Failed to rotate credentials", resource_id=resource_id, status=500
            )

        capture_provisioning_event("credential_rotation", "success", team_id=team_id)

        service_id = get_provisioning_service_id(team)
        region = get_instance_region() or "US"
        host = region_to_host(region)

        access_configuration: dict[str, str] = {
            "api_key": team.api_token,
            "host": host,
        }
        if personal_api_key := maybe_create_provisioned_pat(
            user,
            team,
            access_token.application,
            access_token.scope,
            label_prefix=label_prefix,
            access_token=access_token,
            replace_existing=True,
        ):
            access_configuration["personal_api_key"] = personal_api_key

        return Response(
            {
                "status": "complete",
                "id": resource_id,
                "service_id": service_id,
                "complete": {
                    "access_configuration": access_configuration,
                },
            }
        )


class UpdateServiceView(StripeResourceAPIView):
    @extend_schema(exclude=True)
    def post(self, request: Request, resource_id: str) -> Response:
        user = cast(User, request.user)
        access_token = cast(OAuthAccessToken, request.auth)

        team_id = self.parse_resource_team_id(resource_id, access_token)
        team = self.get_team(team_id, resource_id)

        # A config with a non-null application belongs to the partner that provisioned
        # it; a null application is unclaimed (every team gets one by default) and is
        # mutable by any in-scope caller. Reject only a cross-partner mutation.
        owning_application_id = (
            TeamProvisioningConfig.objects.filter(team_id=team_id).values_list("application_id", flat=True).first()
        )
        if owning_application_id is not None and owning_application_id != access_token.application_id:
            raise SpecError(
                "forbidden", "Resource owned by a different provisioning partner", resource_id=resource_id, status=403
            )

        serializer = UpdateServiceSerializer(data=request.data, context={"resource_id": resource_id})
        if not serializer.is_valid():
            raise SpecError("invalid_request", first_error_message(serializer.errors), resource_id=resource_id)
        data = serializer.validated_data
        service_id = data["service_id"]

        billing_result = try_activate_billing_with_spt(data["payment_credentials"], team, user)
        has_spt = billing_result is not None
        if billing_result is False:
            capture_provisioning_event(
                "update_service",
                "error",
                error_code="billing_activation_failed",
                service_id=service_id,
                team_id=team_id,
                has_spt=has_spt,
            )
            raise SpecError(
                "billing_activation_failed",
                "Failed to activate billing with payment credentials",
                resource_id=resource_id,
            )

        if service_id == PAY_AS_YOU_GO_SERVICE_ID and billing_result is None:
            capture_provisioning_event(
                "update_service",
                "error",
                error_code="requires_payment_credentials",
                service_id=service_id,
                team_id=team_id,
            )
            raise SpecError(
                "requires_payment_credentials", "Payment credentials required for paid plan", resource_id=resource_id
            )

        set_provisioning_service_id(team, service_id)

        region = get_instance_region() or "US"
        host = region_to_host(region)

        capture_provisioning_event(
            "update_service",
            "success",
            service_id=service_id,
            team_id=team_id,
            has_spt=has_spt,
            billing_result=str(billing_result),
        )

        return Response(
            {
                "status": "complete",
                "id": resource_id,
                "service_id": service_id,
                "complete": {
                    "access_configuration": {
                        "api_key": team.api_token,
                        "host": host,
                    },
                },
            }
        )


class ResourceRemoveView(StripeResourceAPIView):
    """Detaches the resource from the orchestrator: removes it from the token's
    scope and clears provisioning metadata. Preserves the underlying team and
    user data so the customer can still access PostHog directly."""

    authentication_classes = [StripeRevokingBearerAuthentication]

    @extend_schema(exclude=True)
    def post(self, request: Request, resource_id: str) -> Response:
        access_token = cast(OAuthAccessToken, request.auth)

        team_id = self.parse_resource_team_id(resource_id, access_token)

        # One transaction, so a failure keeps the mapping, the token scopes and the keys, and the partner
        # can retry the removal. A deleted mapping alone drops the team from the next refreshed token.
        with transaction.atomic():
            # Connection locks, then the application lock, before the mapping and the tokens: the
            # order both token refresh paths take them, so a refresh that runs during the removal
            # waits for it and then reads its scope without the removed team.
            if access_token.application_id is not None:
                lock_partner_connections_for_team(access_token.application_id, team_id)
                lock_application(access_token.application_id)
            try:
                # Clear the mapping only if it is unclaimed or owned by the caller's
                # application; an in-scope partner must not delete another partner's
                # provisioning mapping for the same team.
                # TODO: latent gap - when the config is owned by another application
                # the delete is silently skipped, yet the team is still stripped
                # from token scopes and "removed" is returned, so the mapping
                # survives with no signal to the caller.
                config = TeamProvisioningConfig.objects.filter(team_id=team_id).first()
                if config is not None and config.application_id in (None, access_token.application_id):
                    config.delete()
            except Exception:
                capture_exception(additional_properties={"team_id": team_id, "step": "remove_provisioning_config"})
                capture_provisioning_event(
                    "resource_removed", "error", team_id=team_id, error_code="remove_config_failed"
                )
                raise SpecError("remove_failed", "Failed to remove resource", resource_id=resource_id, status=500)

            remove_team_from_token_scopes(access_token, team_id)

            # After the scope change, so a mint that locked a token before it has committed its key.
            if access_token.application is not None:
                delete_provisioned_pats(access_token.application, team_id=team_id)

        capture_provisioning_event("resource_removed", "success", team_id=team_id)

        return Response({"status": "removed", "id": resource_id})


# ---------------------------------------------------------------------------
# POST /provisioning/deep_links
# ---------------------------------------------------------------------------


class DeepLinksView(StripeResourceAPIView):
    @extend_schema(exclude=True)
    def post(self, request: Request) -> Response:
        access_token = cast(OAuthAccessToken, request.auth)

        # A deep link logs its user straight in, so reaching this namespace is not enough.
        if not access_token.application.provisioning.can_issue_deep_links:
            capture_provisioning_event("deep_link_created", "not_enabled", partner=access_token.application)
            raise SpecError(
                "deep_links_not_enabled",
                "Deep links are not enabled for this partner",
                status=403,
            )

        serializer = DeepLinkSerializer(data=request.data)
        if not serializer.is_valid():
            raise SpecError("invalid_request", first_error_message(serializer.errors))
        data = serializer.validated_data

        # `purpose` is a free-form label retained for analytics. `path` is the generic
        # destination: any in-app path the partner wants the user to land on after login.
        purpose = data["purpose"]
        path = data["path"]
        if path and not is_safe_deep_link_path(path):
            capture_provisioning_event(
                "deep_link_created", "invalid_path", partner=access_token.application, purpose=purpose
            )
            raise SpecError("invalid_path", "path must be a relative in-app path beginning with a single '/'")

        scoped_teams = access_token.scoped_teams or []
        team_id = scoped_teams[0] if scoped_teams else None

        region = get_instance_region() or "US"
        host = region_to_host(region)

        token_family = oauth_connection_family(access_token)
        if token_family is None:
            capture_provisioning_event("deep_link_created", "connection_not_live", partner=access_token.application)
            raise SpecError("invalid_token", "This access token no longer belongs to a live connection.", status=401)

        token = secrets.token_urlsafe(32)
        set_signed_record(
            provisioning_cache,
            ProvisioningRecordType.STRIPE_DEEP_LINK,
            f"{DEEP_LINK_CACHE_PREFIX}{token}",
            {
                "user_id": access_token.user_id,
                "application_id": str(access_token.application_id),
                "token_family": str(token_family),
                "team_id": team_id,
                "purpose": purpose,
                "path": path or None,
            },
            timeout=DEEP_LINK_TTL_SECONDS,
        )

        expires_at = timezone.now() + timedelta(seconds=DEEP_LINK_TTL_SECONDS)

        url = f"{host}/api/partners/stripe/login?token={token}"
        if team_id:
            url += f"&team_id={team_id}"

        capture_provisioning_event(
            "deep_link_created", "success", partner=access_token.application, purpose=purpose, team_id=team_id
        )

        return Response(
            {
                "purpose": purpose,
                "url": url,
                "expires_at": expires_at.isoformat(),
            }
        )
