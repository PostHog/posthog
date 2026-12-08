import json
import uuid
import hashlib
import calendar
from collections.abc import Callable, Iterable
from contextvars import ContextVar
from datetime import datetime, timedelta
from functools import wraps
from typing import Any, TypedDict, cast
from urllib.parse import parse_qs, urlparse

from django.conf import settings
from django.core.exceptions import DisallowedRedirect
from django.db import DatabaseError, OperationalError, transaction
from django.http import HttpRequest, HttpResponse, JsonResponse
from django.utils import timezone
from django.utils.decorators import method_decorator
from django.views.decorators.csrf import csrf_exempt

import structlog
import posthoganalytics
from oauth2_provider.compat import login_not_required
from oauth2_provider.exceptions import FatalClientError, OAuthToolkitError
from oauth2_provider.http import OAuth2ResponseRedirect
from oauth2_provider.models import AbstractApplication
from oauth2_provider.oauth2_validators import OAuth2Validator
from oauth2_provider.settings import oauth2_settings
from oauth2_provider.views import (
    ClientProtectedScopedResourceView,
    JwksInfoView,
    RevokeTokenView,
    TokenView,
    UserInfoView,
)
from oauth2_provider.views.mixins import OAuthLibMixin
from oauthlib.common import Request as OauthlibRequest
from oauthlib.oauth2 import InvalidClientError, InvalidClientIdError, InvalidGrantError
from redis.exceptions import RedisError
from rest_framework import serializers, status
from rest_framework.exceptions import AuthenticationFailed, NotFound, PermissionDenied
from rest_framework.permissions import IsAuthenticated
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.views import APIView

from posthog.api import id_jag
from posthog.api.oauth.cimd import (
    CIMD_THROTTLE_CLASSES,
    CIMDFetchError,
    CIMDSigningKeyMissingError,
    CIMDValidationError,
    enqueue_cimd_refresh_if_stale,
    get_or_create_cimd_application,
    is_cimd_client_id,
)
from posthog.api.oauth.claims import OIDC_CLAIMS
from posthog.api.oauth.client_assertion import (
    PRIVATE_KEY_REQUIRED_MESSAGE,
    ClientAssertionError,
    ResolvedClientAssertion,
    expected_assertion_audiences,
    resolve_client_assertion,
    verify_client_assertion,
)
from posthog.api.oauth.client_auth import verify_client_secret
from posthog.api.oauth.connect_setup_step import connect_setup_step_context
from posthog.api.oauth.device import (
    DEVICE_CODE_GRANT_TYPE,
    DEVICE_POLL_WAITING_ERRORS,
    device_token_response,
    token_server_kwargs,
)
from posthog.api.oauth.ema_issuer import (
    EMA_SETUP_TOKEN_EXPIRES_SECONDS,
    EmaSetupError,
    client_may_manage_ema_issuer,
    ema_consent_context,
    ema_setup_endpoint,
    impersonation_refused,
    requests_ema_issuer,
    validate_ema_grant,
)
from posthog.api.oauth.mcp_resource_scopes import build_oauth_mcp_consent_context, is_trusted_posthog_mcp_resource
from posthog.api.oauth.metadata import (
    Document,
    authorization_server_metadata,
    openid_provider_metadata,
    protected_resource_metadata,
)
from posthog.api.oauth.oauthlib_core import translate_scope_param
from posthog.api.oauth.step_up import resolve_step_up_grant
from posthog.api.oauth.toolbar_service import sync_toolbar_scope_ceiling_on_refresh
from posthog.auth import (
    IDJagAccessTokenAuthentication,
    OAuthAccessTokenAuthentication,
    SessionAuthentication,
    WorkloadAccessTokenAuthentication,
)
from posthog.helpers.impersonation import get_original_user_from_session, is_impersonated_session
from posthog.helpers.oauth_pending_connection import (
    PENDING_OAUTH_CONNECTION_COOKIE,
    PendingOAuthConnection,
    clear_pending_oauth_connection_cookie,
    set_pending_oauth_connection_cookie,
)
from posthog.helpers.two_factor_session import enforce_credential_two_factor, missing_two_factor_step
from posthog.ip_restrictions import enforce_credential_ip_restrictions, enforce_ip_restrictions
from posthog.llm.wizard_blocklist import GATEWAY_BEARING_SCOPES, WIZARD_BLOCKED_DETAIL
from posthog.middleware import is_read_only_impersonation
from posthog.models import OAuthAccessToken, OAuthApplication, Organization, Team, User
from posthog.models.oauth import (
    OAuthApplicationAccessLevel,
    OAuthGrant,
    OAuthRefreshToken,
    lock_oauth_connection,
    revoke_oauth_refresh_family,
    revoke_oauth_session,
    revoke_oauth_token_family,
)
from posthog.permissions import TimeSensitiveActionPermission, request_allows_sensitive_action
from posthog.scopes.catalog import translate_renamed_scopes
from posthog.scopes.ceilings import (
    clamp_scopes_to_ceiling,
    effective_ceiling,
    grantable_ceiling,
    is_truncated_scope_request,
    narrow_scopes_to_ceiling,
    resolve_ceiling,
    resolve_requested_scopes,
    scopes_outside_ceiling,
)
from posthog.scopes.checks import downgrade_scopes_to_read_only
from posthog.scopes.oauth import ALWAYS_ALLOWED_SCOPES, EMA_ISSUER_MANAGE_SCOPE
from posthog.security.url_validation import has_ambiguous_authority
from posthog.user_permissions import UserPermissions
from posthog.utils import absolute_uri, get_instance_region, get_trusted_client_ip, render_template
from posthog.views import login_required
from posthog.workload_identity import token_exchange as workload_token_exchange

from products.access_control.backend.facade.api import user_organizations_use_access_controls
from products.security.backend.facade.api import access_refused as security_access_refused
from products.security.backend.facade.contracts import SubjectInput as SecuritySubject
from products.security.backend.facade.enums import Surface as SecuritySurface

logger = structlog.get_logger(__name__)


# Extended access-token TTL for clients that rarely re-authorize: dynamically
# registered (DCR/CIMD) clients that don't reliably refresh, and first-party
# PostHog apps. Safe to extend because these tokens stay opaque and DB-backed:
# every request revalidates the token against the DB, so revoking an app's
# sessions deletes its token rows and takes effect immediately regardless of TTL.
EXTENDED_ACCESS_TOKEN_EXPIRE_SECONDS = 60 * 60 * 24 * 7  # 7 days


# Clients for which we must NOT issue refresh tokens. The token response will omit
# "refresh_token" and no OAuthRefreshToken row will be created. Entries are matched
# against the app's client_id, which for a CIMD client is its metadata-document URL.
CLIENT_IDS_WITHOUT_REFRESH_TOKEN: frozenset[str] = frozenset(
    {
        # PostHog Wizard CLI (CIMD) — short-lived auth, no persistent session needed.
        "https://us.posthog.com/api/oauth/wizard/client-metadata",
        "https://eu.posthog.com/api/oauth/wizard/client-metadata",
    }
)

# Sentinel for the per-request impersonator_id cache so None (no impersonator) is
# distinguishable from "not resolved yet".
_IMPERSONATOR_CACHE_UNSET: object = object()

# Paths this endpoint answers on, so a private_key_jwt assertion minted for either the
# issuer or the token_endpoint advertised in discovery is accepted (RFC 7523 section 3).
# Both slash forms are listed because opt_slash_path serves the route with and without one.
STANDARD_TOKEN_ENDPOINT_PATHS = ("/oauth/token/", "/oauth/token")


def cloud_region() -> str | None:
    """`US` or `EU` when running on PostHog Cloud, else None."""
    cloud = get_instance_region()
    return cloud if cloud in ("US", "EU") else None


def get_region_info() -> dict | None:
    """Return region metadata if running on PostHog Cloud US/EU, else None."""
    region = cloud_region()
    if region is None:
        return None
    return {"posthog_region": region.lower(), "posthog_base_url": settings.SITE_URL}


# The host the other PostHog Cloud region answers on, so an unknown client_id can name it.
_OTHER_CLOUD_REGION_HOST = {"US": "https://eu.posthog.com", "EU": "https://us.posthog.com"}

# Why the last CIMD client_id failed to resolve, as (client_id, reason). oauthlib's
# InvalidClientIdError doesn't carry the request, so this is how error_response learns the
# reason. validate_client_id resets it on every call, and error_response only uses it for the
# same client_id.
_cimd_resolution_error: ContextVar[tuple[str, CIMDFetchError | CIMDValidationError] | None] = ContextVar(
    "cimd_resolution_error", default=None
)


def unknown_client_id_description(client_id: str | None, cimd_error: str | None = None) -> str:
    """Describe an unknown `client_id` so the client can act on the 400.

    An OAuth application exists in one region only, and a request sent to the other
    region fails the client lookup with nothing to separate it from a typo. Naming the
    region is what makes that case recognizable.

    A CIMD client_id is a metadata URL resolved on demand rather than a registration
    we hold, so it fails for a different reason and gets a different description. When
    /authorize knows why the document failed, `cimd_error` names it. CIMD errors are
    written to be shown to the client: they describe the client's own public document.
    """
    if is_cimd_client_id(client_id):
        if cimd_error:
            return (
                f"PostHog could not use the client metadata document at this client_id: {cimd_error[:500].rstrip('.')}."
            )
        return (
            "PostHog could not read the client metadata document at this client_id. "
            "Check that the URL is reachable over HTTPS and returns valid client metadata."
        )

    region = cloud_region()
    other_host = _OTHER_CLOUD_REGION_HOST.get(region or "")
    if other_host is None:
        return "No OAuth application is registered with this client_id. Check the client_id, or register the application again."

    return (
        f"No OAuth application is registered with this client_id in the {region} region. "
        f"An application belongs to the region it was created in. If you created it on {other_host}, "
        f"send the authorization request to {other_host} instead. Otherwise check the client_id."
    )


# Substrings identifying transient database failures that OAuth clients should retry.
# PgBouncer (port 6543) kills queries waiting too long for a backend connection with
# `query_wait_timeout`, and surfaces dropped/reset backend connections as connection
# failures. Both are retryable rather than permanent, so map them to a 503 instead of
# letting them escape as an unhandled 500.
_TRANSIENT_DB_ERROR_MARKERS = (
    "query_wait_timeout",
    "server closed the connection unexpectedly",
    "connection failed",
)


def _is_transient_db_error(error: Exception) -> bool:
    message = str(error)
    return any(marker in message for marker in _TRANSIENT_DB_ERROR_MARKERS)


def _temporarily_unavailable_response(retry_after_seconds: int = 1) -> JsonResponse:
    """RFC 6749 `temporarily_unavailable` response with HTTP 503 and Retry-After.

    Use for transient failures (e.g. database connection-pool saturation) so OAuth
    clients back off and retry instead of treating the request as permanently failed.
    """
    response = JsonResponse(
        {
            "error": "temporarily_unavailable",
            "error_description": "The authorization server is temporarily unable to handle the request. Please retry.",
        },
        status=503,
    )
    response["Retry-After"] = str(retry_after_seconds)
    return response


def _impersonator_id_for_request(request) -> int | None:
    """Return the staff user id that should tag any OAuth token minted on behalf of this request.

    Returns the original (staff) user's id when the Django session is an active impersonation
    session, otherwise None. Threaded through oauthlib via the `credentials` dict so the
    validator can stamp `impersonated_by` on the grant / access token / refresh token.
    """
    if not is_impersonated_session(request):
        return None
    original_user = get_original_user_from_session(request)
    return original_user.pk if original_user else None


def _registration_type(application: OAuthApplication) -> str:
    if application.is_cimd_client:
        return "cimd"
    return "dcr" if application.is_dcr_client else "manual"


def _oauth_app_event_properties(application: OAuthApplication) -> dict:
    """Client identity shared by every `oauth_*` analytics event, so the funnel from
    `oauth_authorization_requested` through to `oauth_token_issued` breaks down by the
    same client dimensions at every step."""
    return {
        "client_name": application.name,
        "app_id": str(application.pk),
        "registration_type": _registration_type(application),
        "is_verified": application.is_verified,
        "is_first_party": application.is_first_party,
        **({"cimd_url": application.client_id} if application.is_cimd_client else {}),
    }


def _provisioning_signing_properties(application: OAuthApplication, *, signed: bool) -> dict:
    if not application.is_provisioning_partner:
        return {}
    return {"provisioning_signing": application.provisioning_signing.request_tag(signed=signed)}


def _token_error_code(response: HttpResponse) -> str:
    """RFC 6749 §5.2 error code from a token-endpoint failure, falling back to the status
    code when the body isn't the documented JSON shape."""
    try:
        payload = json.loads(response.content)
    except (json.JSONDecodeError, ValueError, UnicodeDecodeError):
        return f"http_{response.status_code}"
    if isinstance(payload, dict) and isinstance(payload.get("error"), str):
        return payload["error"]
    return f"http_{response.status_code}"


def _scoped_organization_ids(
    user: User,
    access_level: str | None,
    scoped_organization_ids: list[str] | None,
    scoped_team_ids: list[int] | None,
) -> set[uuid.UUID]:
    """Resolve the set of organizations a grant with this access scope would reach.

    `all` access (or any unscoped grant) reaches every organization the user belongs to;
    `organization` access is the listed organizations; `team` access is the organizations
    owning the listed teams.
    """
    if access_level == OAuthApplicationAccessLevel.ORGANIZATION.value and scoped_organization_ids:
        return {uuid.UUID(str(org_id)) for org_id in scoped_organization_ids}
    if access_level == OAuthApplicationAccessLevel.TEAM.value and scoped_team_ids:
        return set(Team.objects.filter(pk__in=scoped_team_ids).values_list("organization_id", flat=True))
    return set(user.organizations.values_list("id", flat=True))


def _impersonation_ai_processing_block(
    request,
    *,
    access_level: str | None = None,
    scoped_organization_ids: list[str] | None = None,
    scoped_team_ids: list[int] | None = None,
) -> Response | None:
    """Block OAuth during impersonation when an in-scope organization has disabled AI data processing.

    Some organizations explicitly opt out of AI processing of their data
    (`Organization.is_ai_data_processing_approved`). A staff member impersonating a customer
    must not be able to grant an OAuth client access to that data in that case (the MCP being
    the motivating case). This does not apply to customers authorizing a client themselves —
    they have already consented for their own data.

    Mirrors the fail-closed check used elsewhere for AI features: only an explicit `True`
    counts as approved, so a null/unset value is treated as not approved. Returns a 403
    `Response` to short-circuit with, or `None` to proceed.
    """
    if not is_impersonated_session(request):
        return None

    organization_ids = _scoped_organization_ids(request.user, access_level, scoped_organization_ids, scoped_team_ids)
    if not organization_ids:
        return None

    has_disabled_org = (
        Organization.objects.filter(id__in=organization_ids).exclude(is_ai_data_processing_approved=True).exists()
    )
    if not has_disabled_org:
        return None

    return Response(
        {
            "error": "access_denied",
            "error_description": "This organization has disabled AI data processing, so it cannot be authorized for an OAuth client while impersonating.",
        },
        status=status.HTTP_403_FORBIDDEN,
    )


def _gateway_blocklist_block(
    request,
    scopes: str | Iterable[str],
    *,
    access_level: str | None = None,
    scoped_organization_ids: list[str] | None = None,
    scoped_team_ids: list[int] | None = None,
) -> Response | None:
    """Refuse a blocklisted identity a grant carrying an LLM gateway scope.

    Keyed on the scope rather than the wizard's client id, so another first-party
    app whose ceiling includes it is not an evasion route.

    Asked against every organization the grant would reach, so a ban naming one of
    them refuses a credential that bundles it with others.

    Refuses the whole authorization rather than dropping the scope, so a ban costs
    a bundled client its sign-in too. Deliberate for an abuse ban, and the one
    departure from this module's clamp-don't-reject policy. Returns a 403 to
    short-circuit with, or None.
    """
    # One caller holds the scopes as a list, another as the raw space-delimited
    # string, which a bare set() would degrade into characters matching nothing.
    requested = set(scopes.split() if isinstance(scopes, str) else scopes)
    if not GATEWAY_BEARING_SCOPES & requested:
        return None
    organization_ids = _scoped_organization_ids(request.user, access_level, scoped_organization_ids, scoped_team_ids)
    try:
        refused = security_access_refused(
            SecuritySubject(
                email=request.user.email,
                user_uuid=str(request.user.uuid),
                organization_ids=tuple(str(organization_id) for organization_id in organization_ids),
                ip=get_trusted_client_ip(getattr(request, "_request", request)),
            ),
            SecuritySurface.AI_GATEWAY,
            call_site="oauth_authorize",
        )
    except Exception:
        logger.exception("security_access_check_site_failed", call_site="oauth_authorize")
        refused = False
    if not refused:
        return None
    return Response(
        {"error": "access_denied", "error_description": WIZARD_BLOCKED_DETAIL},
        status=status.HTTP_403_FORBIDDEN,
    )


class OAuthAuthorizationContext(TypedDict):
    user: User


class OAuthAuthorizationSerializer(serializers.Serializer):
    client_id = serializers.CharField()
    redirect_uri = serializers.CharField(required=False, allow_null=True, default=None)
    response_type = serializers.CharField(required=False)
    state = serializers.CharField(required=False, allow_null=True, default=None)
    code_challenge = serializers.CharField(required=False, allow_null=True, default=None)
    code_challenge_method = serializers.CharField(required=False, allow_null=True, default=None)
    nonce = serializers.CharField(required=False, allow_null=True, default=None)
    claims = serializers.CharField(required=False, allow_null=True, default=None)
    scope = serializers.CharField(allow_blank=True)
    allow = serializers.BooleanField()
    prompt = serializers.CharField(required=False, allow_null=True, default=None)
    approval_prompt = serializers.CharField(required=False, allow_null=True, default=None)
    access_level = serializers.ChoiceField(choices=[level.value for level in OAuthApplicationAccessLevel])
    scoped_organizations = serializers.ListField(
        child=serializers.CharField(), required=False, allow_null=True, default=[]
    )
    scoped_teams = serializers.ListField(child=serializers.IntegerField(), required=False, allow_null=True, default=[])

    def __init__(self, *args, **kwargs):
        context = kwargs.get("context", {})
        if "user" not in context:
            raise ValueError("OAuthAuthorizationSerializer requires 'user' in context")
        super().__init__(*args, **kwargs)

    def validate_scope(self, scope: str) -> str:
        return translate_scope_param(scope)

    def validate(self, attrs: dict) -> dict:
        # A denial needs no scope, so the field accepts a blank one. A grant still does.
        if attrs.get("allow") and not attrs.get("scope", "").strip():
            raise serializers.ValidationError({"scope": "This field may not be blank."})
        return attrs

    def _is_denial(self) -> bool:
        """Whether the request refuses the grant rather than making one.

        A denial mints nothing, so the scoping controls it carries are irrelevant. Without
        this the consent screen can reach a state it cannot leave: pick "Organizations",
        select none, and both Authorize and Cancel fail the same validator, so the person
        cannot even refuse.
        """
        try:
            return not self.fields["allow"].to_internal_value(self.initial_data.get("allow"))
        except (serializers.ValidationError, TypeError):
            return False

    def validate_scoped_organizations(self, scoped_organization_ids: list[str]) -> list[str]:
        if self._is_denial():
            return []
        access_level = self.initial_data.get("access_level")
        requesting_user: User = self.context["user"]
        user_permissions = UserPermissions(requesting_user)
        org_memberships = user_permissions.organization_memberships

        if access_level == OAuthApplicationAccessLevel.ORGANIZATION.value:
            if not scoped_organization_ids or len(scoped_organization_ids) == 0:
                raise serializers.ValidationError("scoped_organizations is required when access_level is organization")
            try:
                organization_uuids = [uuid.UUID(org_id) for org_id in scoped_organization_ids]
                for org_uuid in organization_uuids:
                    if org_uuid not in org_memberships or not org_memberships[org_uuid].effective_level:
                        raise serializers.ValidationError("Invalid organization specified or you do not have access.")
            except ValueError:
                raise serializers.ValidationError("Invalid organization UUID provided in scoped_organizations.")
            return scoped_organization_ids
        elif scoped_organization_ids and len(scoped_organization_ids) > 0:
            raise serializers.ValidationError(
                f"scoped_organizations is not allowed when access_level is {access_level}"
            )
        return []

    def validate_scoped_teams(self, scoped_team_ids: list[int]) -> list[int]:
        if self._is_denial():
            return []
        access_level = self.initial_data.get("access_level")
        requesting_user: User = self.context["user"]
        user_permissions = UserPermissions(requesting_user)

        if access_level == OAuthApplicationAccessLevel.TEAM.value:
            if not scoped_team_ids or len(scoped_team_ids) == 0:
                raise serializers.ValidationError("scoped_teams is required when access_level is team")

            teams = Team.objects.filter(pk__in=scoped_team_ids)
            if len(teams) != len(scoped_team_ids):
                raise serializers.ValidationError("Invalid team specified or you do not have access.")

            for team in teams:
                if user_permissions.team(team).effective_membership_level is None:
                    raise serializers.ValidationError("Invalid team specified or you do not have access.")
            return scoped_team_ids
        elif scoped_team_ids and len(scoped_team_ids) > 0:
            raise serializers.ValidationError(f"scoped_teams is not allowed when access_level is {access_level}")
        return []


class OAuthValidator(OAuth2Validator):
    def _check_secret(self, provided_secret, stored_secret):
        """Reject a blank secret, which the library's own implementation accepts.

        An application registered for ``private_key_jwt`` is confidential but holds no
        secret, so its column stores ``make_password("")``. The library compares with a bare
        ``check_password``, which returns True for an empty input against that hash, so such
        a client would authenticate here having presented no credential at all.
        """
        return verify_client_secret(provided_secret, stored_secret)

    def _is_dynamic_client(self, request) -> bool:
        """Check if the client was registered dynamically (DCR or CIMD)."""
        if hasattr(request, "client") and request.client:
            return getattr(request.client, "is_dcr_client", False) or getattr(request.client, "is_cimd_client", False)
        return False

    def _is_device_client(self, request) -> bool:
        client = getattr(request, "client", None)
        return getattr(client, "authorization_grant_type", None) == DEVICE_CODE_GRANT_TYPE

    def _is_first_party_client(self, request) -> bool:
        """Check if the client is a first-party PostHog application."""
        if hasattr(request, "client") and request.client:
            return bool(getattr(request.client, "is_first_party", False))
        return False

    def _should_skip_refresh_token(self, request) -> bool:
        # No refresh tokens for impersonation-minted tokens.
        if self._get_impersonator_id(request) is not None or requests_ema_issuer(getattr(request, "scopes", None)):
            return True

        client_key: str | None = None
        if hasattr(request, "client") and request.client:
            client_key = getattr(request.client, "client_id", None)
        return bool(client_key and client_key in CLIENT_IDS_WITHOUT_REFRESH_TOKEN)

    def _load_application(self, client_id, request):
        """
        Load the application from the database.

        Does NOT fetch metadata — that only happens in validate_client_id().
        """

        assert hasattr(request, "client"), '"request" instance has no "client" attribute'

        # Already fetched previously before, just return what's been validated already
        if request.client:
            return request.client

        if not client_id:
            return None

        app = OAuthApplication.objects.filter(client_id=client_id).first()

        if app is None or not app.is_usable(request):
            return None

        request.client = app
        return request.client

    def client_authentication_required(self, request, *args, **kwargs):
        """Route assertions to verification, and let credential-less CIMD private_key_jwt
        clients fall back to public PKCE semantics on code and refresh exchanges.

        Keyed on the raw ``client_assertion`` field, not on whether it resolves: any
        presented assertion, including one whose ``client_assertion_type`` is missing or
        wrong, requires authentication and so gets verified rather than ignored. Without
        that, an invalid assertion would silently downgrade into a successful bare-public
        exchange, and the ``client_auth_method`` funnel stamp (also keyed on the raw
        field) would count unverified traffic as assertion adoption.

        The credential-less fallback exists because a CIMD client's auth method is
        partner-declared metadata we re-read hourly, and registration marks a
        private_key_jwt declarer confidential. Enforcing that declaration locks out a
        partner whose runtime still authenticates with ``none`` (because it never re-reads
        our server metadata to learn we accept assertions) from every code and refresh
        exchange, in place and with no operator involved on either side. PKCE remains the
        enforced baseline for the fallback, exactly as for any public client. The
        grant-type gate in ``_credentialless_cimd_private_key_jwt_client`` keeps the
        fallback off revocation, which shares this validator.
        """
        if getattr(request, "client_assertion", None):
            return True
        if self._credentialless_cimd_private_key_jwt_client(request) is not None:
            return False
        return super().client_authentication_required(request, *args, **kwargs)

    def authenticate_client_id(self, request_client_id, request, *args, **kwargs):
        """The library rejects any confidential client here; permit the credential-less
        CIMD private_key_jwt shape that client_authentication_required routed this way.

        This is the point a fallback exchange is accepted, so the stale-metadata refresh
        rides on it just as it does on the assertion path: without the enqueue, a client
        living on credential-less refresh grants would keep stale scopes and config
        forever."""
        if super().authenticate_client_id(request_client_id, request, *args, **kwargs):
            self._refuse_unsigned_provisioning_partner(request)
            return True
        app = self._credentialless_cimd_private_key_jwt_client(request)
        if app is None:
            return False
        if app.is_cimd_client:
            self._enqueue_cimd_metadata_refresh(app.client_id)
        return True

    def _credentialless_cimd_private_key_jwt_client(self, request) -> OAuthApplication | None:
        """The shape the public-PKCE fallback accepts: a code or refresh exchange for a
        CIMD private_key_jwt client presenting no credential of any kind. Any presented
        credential (assertion, secret, Basic auth) disqualifies the request so it
        authenticates or fails, and the grant-type gate excludes requests without a token
        grant, which is how revocation stays on the declared method.

        Provisioning partners never get it. The key is the credential their registration is
        built on, and the fallback would hand every partner a way to downgrade itself by
        sending nothing."""
        if getattr(request, "grant_type", None) not in ("authorization_code", "refresh_token"):
            return None
        if getattr(request, "client_assertion", None):
            return None
        if self._extract_basic_auth(request):
            return None
        if getattr(request, "client_secret", None):
            return None
        app = self._load_application(getattr(request, "client_id", None) or "", request)
        if app is None or not app.is_cimd_client or not app.uses_private_key_jwt_auth:
            return None
        if app.is_provisioning_partner:
            return None
        return app

    def authenticate_client(self, request, *args, **kwargs):
        """Authenticate a client presenting ``private_key_jwt`` (RFC 7523).

        CIMD clients that hold a jwks_uri never receive a secret, so the library's
        secret-based paths cannot authenticate them — confidential partners, whose signature
        is required, and public CIMD clients that publish keys and sign opportunistically,
        whose signature is only ever a bonus (see ``_authenticate_client_assertion``). A
        client presenting a signed assertion is verified here against the keys it publishes;
        every other client falls through to the library's HTTP Basic and request-body secret
        checks.
        """
        if self._authenticate_client_assertion(request):
            return True
        if not super().authenticate_client(request, *args, **kwargs):
            return False
        self._refuse_unsigned_provisioning_partner(request)
        return True

    @staticmethod
    def _refuse_unsigned_provisioning_partner(request) -> None:
        # Only grants issue tokens. Revocation shares this validator and must keep working, so a
        # refused partner can still kill the tokens it holds.
        if not getattr(request, "grant_type", None):
            return
        client = getattr(request, "client", None)
        if client is not None and client.requires_provisioning_signature:
            raise InvalidClientError(description=PRIVATE_KEY_REQUIRED_MESSAGE, request=request)

    @staticmethod
    def _enqueue_cimd_metadata_refresh(client_id: str) -> None:
        """Token and refresh exchanges never pass through validate_client_id, which is
        where a CIMD document is normally re-read, so a client living on refresh grants
        alone would otherwise keep a stale auth method or key source forever.
        Best-effort: a broker outage must not fail an otherwise valid exchange."""
        try:
            enqueue_cimd_refresh_if_stale(client_id)
        except Exception as e:
            logger.warning(
                "oauth_cimd_refresh_enqueue_error",
                client_id=client_id,
                error=str(e),
                error_type=type(e).__name__,
            )

    @staticmethod
    def _resolve_request_assertion(request) -> ResolvedClientAssertion | None:
        return resolve_client_assertion(
            getattr(request, "client_assertion", None) or "",
            getattr(request, "client_assertion_type", None) or "",
            getattr(request, "client_id", None) or "",
        )

    def _authenticate_client_assertion(self, request) -> bool:
        assertion = self._resolve_request_assertion(request)
        if assertion is None:
            return False
        # oauthlib's device grant authenticates a confidential client twice per request. The first
        # check spends the assertion's jti, so a second verification would reject it as a replay.
        # Read from `__dict__` only: oauthlib's Request answers a missing attribute from the request
        # parameters, so getattr would let a caller send the "verified" value itself.
        if request.__dict__.get("verified_client_assertion") == assertion.client_assertion:
            return True

        app = self._load_application(assertion.client_id, request)
        # jwks_uri alone gates this, not client_type: a public CIMD client may publish keys
        # and start signing before any partner registration. What's REQUIRED is a separate
        # question, decided by client_type via client_authentication_required.
        if app is None or not app.jwks_uri:
            return False

        if app.is_cimd_client:
            self._enqueue_cimd_metadata_refresh(app.client_id)

        try:
            verify_client_assertion(
                app,
                assertion.client_assertion,
                audiences=expected_assertion_audiences(*STANDARD_TOKEN_ENDPOINT_PATHS),
            )
        except ClientAssertionError as e:
            logger.warning("oauth_client_assertion_rejected", client_id=assertion.client_id, error=str(e))
            return False

        request.client = app
        request.verified_client_assertion = assertion.client_assertion
        return True

    # PostHog deliberately does NOT support OIDC silent authentication (`prompt=none`). Every
    # authorization must go through the interactive login + consent prompt — we never issue a
    # token without showing UI. oauthlib gates `prompt=none` on two validators in sequence
    # (validate_silent_login then validate_silent_authorization); neither the base class nor
    # django-oauth-toolkit implements them, so both default to NotImplementedError -> 500. We
    # override both so that every `prompt=none` request is instead rejected with a
    # spec-compliant OIDC error, forcing the client into the normal interactive flow.

    def validate_silent_login(self, request) -> bool:
        # First gate. We don't authorize silently regardless, but reporting real login state
        # here yields the correct rejection error: a logged-out user gets `login_required`,
        # while a logged-in user passes this gate and is rejected by validate_silent_authorization
        # below with `consent_required`.
        user = getattr(request, "user", None)
        return bool(user and getattr(user, "is_authenticated", False))

    def validate_silent_authorization(self, request) -> bool:
        # Second gate — the one that actually disables silent authentication. Always False, so
        # oauthlib raises `consent_required` for any authenticated `prompt=none` request instead
        # of completing the grant (or crashing with NotImplementedError -> 500).
        #
        # This gate is only reached when the user is authenticated, which is precisely the
        # silent-auth case `prompt=none` is meant to enable: oauthlib attaches request.user via
        # credentials only in create_authorization_response (POST allow, first-party auto-grant,
        # auto-approval), not in validate_authorization_request. Overriding validate_silent_login
        # alone would leave the 500 in place for exactly that case.
        return False

    def validate_client_id(self, client_id, request, *args, **kwargs):
        """
        Validate client_id, supporting CIMD URL-form client_ids.

        For CIMD URLs, always routes through get_or_create_cimd_application()
        so that metadata is refreshed when the cache expires.
        For standard client_ids, loads directly from the database.
        """

        # CIMD URLs always go through get_or_create to ensure metadata refresh
        _cimd_resolution_error.set(None)
        if is_cimd_client_id(client_id):
            try:
                app = get_or_create_cimd_application(client_id)
                request.client = app
                return True
            except (CIMDFetchError, CIMDValidationError) as e:
                logger.warning("cimd_resolution_failed", client_id=client_id, error=str(e), cause=repr(e.__cause__))
                _cimd_resolution_error.set((client_id, e))
                return False

        # Standard UUID lookup
        if self._load_application(client_id, request) is not None:
            return True

        return False

    def validate_redirect_uri(self, client_id, redirect_uri, request, *args, **kwargs):
        """
        Validate redirect_uri, extending RFC 8252 Section 7.3 loopback handling
        to include 'localhost'.

        Django OAuth Toolkit already allows any port for 127.0.0.1 and ::1, but
        not for 'localhost'. Native apps like Claude Code register
        http://localhost/callback and request http://localhost:<ephemeral>/callback.
        """

        # The authorization code is delivered to this URI as given, with no userinfo stripped,
        # so the authority has to be unambiguous rather than merely parseable.
        if has_ambiguous_authority(redirect_uri):
            return False

        if request.client.redirect_uri_allowed(redirect_uri):
            return True

        # Extend RFC 8252 Section 7.3 loopback port flexibility to 'localhost'.
        #
        # DOT's redirect_to_uri_allowed() already skips the port check when the
        # *registered* URI uses http://127.0.0.1 or http://[::1], but 'localhost'
        # is not in that list. Many CIMD clients (e.g. Claude Code) register
        # http://localhost/callback (no port) and then request
        # http://localhost:<ephemeral_port>/callback at runtime.
        #
        # We handle this by stripping the port from the request URI and
        # re-checking against the registered URIs. This only applies when the
        # request URI is http://localhost with an explicit port.
        parsed = urlparse(redirect_uri)
        if parsed.scheme == "http" and parsed.hostname == "localhost" and parsed.port:
            portless = f"http://localhost{parsed.path}"
            if parsed.query:
                portless += f"?{parsed.query}"
            return request.client.redirect_uri_allowed(portless)

        return False

    def validate_scopes(self, client_id, scopes, client, request, *args, **kwargs):
        """Clamp the requested scopes to the per-application ceiling.

        The ceiling is `scopes` plus `optional_scopes` (`ceiling_scopes`), so an app
        using the required/optional split can request its optional scopes too.
        Resolution lives in `clamp_scopes_to_ceiling`. The agentic-provisioning mint
        paths still reject out-of-ceiling scopes via `scopes_within_ceiling`: they mint
        for a partner against scopes that partner declared, so a mismatch there is a
        misconfiguration worth failing on, not a client with a stale pinned list.

        A request naming scopes outside the ceiling is granted the part that is
        inside rather than rejected outright, so one ungrantable scope no longer
        costs the user the whole authorization. The clamped set is written back to
        `request.scopes`, which is what oauthlib grants and reports in the token
        response. Three `/authorize`-specific cases resolve here as well:
        - the client omitting `scope=`, so oauthlib doesn't fall back to just
          `["openid"]` from `DEFAULT_SCOPES`.
        - a request cut off mid-token, which `is_truncated_scope_request` separates
          from an ordinary stale scope. Clamping a cut-off list would drop the
          fragment and stay silent about every scope the cut took with it, so the
          request resolves as if no scope had been sent rather than granting an
          arbitrary prefix of what the client asked for.
        - a `*` request against a *seeded* (non-empty) ceiling, which resolves to
          the ceiling rather than staying a wildcard.

        `*` is still accepted verbatim under an empty ceiling here (legacy PostHog
        Desktop CLI) but never for a self-registered (DCR or CIMD) client, where it
        resolves to the `UNPRIVILEGED_SCOPES` default, and never on the provisioning
        paths. See the flag.

        An EMA setup request (`ema_issuer:manage` alone or with identity scopes, see
        `requests_ema_issuer`) is the one exception to clamping, and the only case that
        returns `False`. A client not allowed to request it gets `invalid_scope` rather than
        a consent screen for some other set of scopes, and an allowed one gets a grant that
        carries nothing else, so its token can do nothing but the EMA setup call.
        `ema_issuer:manage` mixed with resource scopes is clamped away like any scope outside
        the ceiling, because a client that copies the advertised `scopes_supported` into its
        request sends it that way.

        Otherwise this never returns `False`. `/authorize` does not reject on scope grounds:
        scopes are retired and renamed routinely, and a client pinning a hardcoded
        list cannot see that coming, so an ungrantable scope must not cost the user
        their sign-in. A request with nothing grantable yields an identity-only
        token whose resource calls 403; `oauth_scopes_clamped` is what surfaces it.
        """
        if requests_ema_issuer(scopes):
            if not client_may_manage_ema_issuer(client or getattr(request, "client", None)):
                return False
            request.scopes = [EMA_ISSUER_MANAGE_SCOPE]
            return True
        application = client or getattr(request, "client", None)
        grandfathers_wildcard = isinstance(application, OAuthApplication) and not application.is_self_registered
        request.scopes = resolve_requested_scopes(
            list(scopes or []),
            getattr(application, "ceiling_scopes", None) or [],
            allow_wildcard_under_empty_ceiling=grandfathers_wildcard,
        )
        return True

    def get_original_scopes(self, refresh_token, request, *args, **kwargs):
        """Cap refreshed scopes at the application's current ceiling.

        DOT's refresh grant copies the prior access token's scopes verbatim and never
        re-runs `validate_scopes`, so a token minted before a ceiling was tightened would
        keep refreshing into the old, broader set. Intersecting with the app's
        `ceiling_scopes` means a narrowed app drops the removed scopes on the next refresh.

        Always-allowed scopes (OIDC, introspection) pass through, mirroring
        `validate_scopes`. Resolution when the app has a ceiling:
        - a `*` token is left untouched: narrowing it would strip all resource access
          on refresh, and `*` is still issued to legacy clients. Its retirement is
          handled separately in #60330 (coupled to #60342).
        - except for a self-registered (DCR or CIMD) client, whose `*` resolves on
          refresh as `validate_scopes` resolves it at issue time. Otherwise a `*` minted
          before that rule would keep the privileged and hidden scopes on every refresh.
        - a token whose scopes have no overlap with the ceiling can't be narrowed
          without emptying it, so we reject the refresh (`invalid_grant`) — the client
          re-authorizes and gets a token within the current ceiling, rather than
          silently keeping out-of-ceiling access.
        - a token that never held any scope refreshes as an empty grant instead.
          Rejecting that one would loop, since re-authorizing returns the same empty
          grant; its 403s by scope are where the client should find out.
        - except for first-party apps, where an empty grant is rejected
          (`invalid_grant`). `/authorize` auto-grants first-party requests their full
          clamped scope set with no consent screen, so re-authorization cannot return
          another empty grant and the loop above does not apply. A scope-less token
          only arises for them as a corruption artifact (e.g. a refresh racing the
          reuse-protection mass revoke), and letting it refresh forever leaves the
          client silently 403ing on every resource call instead of re-authorizing.

        An empty `ceiling_scopes` (no ceiling) is a no-op. Refresh never enforces the
        required floor — a token consented below a later-declared required set keeps
        its narrower scopes rather than silently widening on refresh.
        """
        original = super().get_original_scopes(refresh_token, request, *args, **kwargs)
        # DOT's base returns the stored scope as a space-delimited string; oauthlib
        # `scope_to_list`s whatever we return, so a list back is fine.
        original_list = original.split() if isinstance(original, str) else list(original)
        # `request.client` is not always populated when oauthlib calls this during the
        # refresh grant, so fall back to resolving the application from the token row.
        application = getattr(request, "client", None)
        if application is None:
            rt = OAuthRefreshToken.objects.filter(token=refresh_token).select_related("application").first()
            application = rt.application if rt else None

        # The toolbar app's ceiling is synced here rather than only on a toolbar launch, because a
        # toolbar that keeps a stored token never launches, and the token also refreshes at this
        # endpoint without the toolbar. The sync updates `application.scopes` before the narrowing below.
        if isinstance(application, OAuthApplication) and sync_toolbar_scope_ceiling_on_refresh(application):
            raise InvalidGrantError(description="Application sessions were revoked; re-authorize.", request=request)

        if isinstance(application, OAuthApplication) and application.is_self_registered and "*" in original_list:
            original_list = clamp_scopes_to_ceiling(original_list, application.ceiling_scopes)

        narrowed = narrow_scopes_to_ceiling(original_list, getattr(application, "ceiling_scopes", None) or [])
        if narrowed == [] and getattr(application, "is_first_party", False):
            logger.warning(
                "oauth_empty_scope_refresh_rejected",
                client_name=getattr(application, "name", "unknown"),
                app_id=str(getattr(application, "pk", "unknown")),
            )
            raise InvalidGrantError(
                description="Token carries no scopes; re-authorize to obtain a scoped token.",
                request=request,
            )
        if narrowed is None:
            # Raised inside oauthlib's validate_token_request, which create_token_response
            # wraps and turns into an RFC 6749 `invalid_grant` 400 — not a 500.
            raise InvalidGrantError(
                description="Token scopes are no longer within the application's allowed scopes; re-authorize.",
                request=request,
            )
        return narrowed

    def rotate_refresh_token(self, request) -> bool:
        """
        Don't rotate refresh tokens for dynamically registered (DCR/CIMD) clients.

        MCP clients (v0, Claude Code, Cursor, etc.) don't reliably save the new
        refresh token returned during rotation, causing sessions to break when
        they reuse the original token after the grace period. This matches the
        behavior of Google, Apple, Okta (for native apps), and AWS Cognito which
        all issue non-rotating refresh tokens.

        Non-dynamic OAuth clients still get rotation per the default setting, and so do
        device-grant clients: they are command-line tools built to store each rotated token.
        Rotation links every access token to its refresh token's family, which lets an RFC 7009
        revoke end one login of a device client instead of all of them.
        """
        if self._is_dynamic_client(request) and not self._is_device_client(request):
            return False
        return oauth2_settings.ROTATE_REFRESH_TOKEN

    def _get_token_expires_in(self, request) -> int:
        """
        Returns access token expiry in seconds.

        Dynamically registered (DCR/CIMD) clients get an extended TTL since they
        don't reliably refresh; first-party PostHog apps get the same extended TTL.
        Device grant clients keep the default TTL: they often run on shared or headless
        machines, and they refresh like any other client.
        Impersonation-minted tokens are capped to the impersonation idle timeout so
        they can't outlive the admin's session. That check comes first so an
        impersonated first-party app can't inherit the longer window.
        An EMA setup token only has to last until the setup call that follows it.
        """
        if requests_ema_issuer(getattr(request, "scopes", None)):
            return EMA_SETUP_TOKEN_EXPIRES_SECONDS
        if self._get_impersonator_id(request) is not None:
            return settings.IMPERSONATION_IDLE_TIMEOUT_SECONDS
        if self._is_first_party_client(request) or (
            self._is_dynamic_client(request) and not self._is_device_client(request)
        ):
            return EXTENDED_ACCESS_TOKEN_EXPIRE_SECONDS
        return oauth2_settings.ACCESS_TOKEN_EXPIRE_SECONDS

    def save_bearer_token(self, token, request, *args, **kwargs):
        """
        Override to use custom token expiry for certain clients, and to serialize a refresh
        against a concurrent revoke of the same connection.

        Sets token["expires_in"] before calling parent, which uses this value
        when calculating the actual expiry datetime stored in the database.
        """
        expires_in = self._get_token_expires_in(request)
        token["expires_in"] = expires_in
        # Impersonation-minted tokens are short-lived and refresh-less so they can't
        # outlive the admin's impersonation session; clients re-auth instead.
        skip_refresh = self._should_skip_refresh_token(request)
        if skip_refresh:
            # Dropping the key short-circuits DOT's refresh-token branch so no
            # OAuthRefreshToken is created and none is returned in the response.
            token.pop("refresh_token", None)
        client_id = getattr(request.client, "client_id", None) if hasattr(request, "client") else None
        logger.info(
            "oauth_save_bearer_token",
            client_id_prefix=str(client_id)[:8] if client_id else "unknown",
            is_dynamic_client=self._is_dynamic_client(request),
            is_first_party=self._is_first_party_client(request),
            expires_in=expires_in,
            refresh_token_suppressed=skip_refresh,
            grant_type=getattr(request, "grant_type", "unknown"),
        )

        presented_refresh_token = getattr(request, "refresh_token_instance", None)
        if not isinstance(presented_refresh_token, OAuthRefreshToken):
            return super().save_bearer_token(token, request, *args, **kwargs)

        # Take the connection lock before `super()`, which is where DOT opens its transaction and
        # locks the refresh-token row: acquiring in the other order would deadlock against
        # `revoke_oauth_session`, which takes this lock and then writes those same rows.
        with transaction.atomic():
            lock_oauth_connection(
                user_id=presented_refresh_token.user_id,
                application_id=presented_refresh_token.application_id,
            )
            # DOT validated this token in autocommit, so while this request waited for the lock a
            # revoke may have deleted the row, or a resource removal may have narrowed its teams.
            # Re-read it so the new tokens copy the committed scope. DOT's own re-read is an
            # unguarded `.get()`, which would surface as a 500 for a deleted row; reject the grant
            # instead so the client re-authorizes.
            was_restricted = bool(presented_refresh_token.scoped_teams or presented_refresh_token.scoped_organizations)
            try:
                presented_refresh_token.refresh_from_db(fields=["scoped_teams", "scoped_organizations"])
            except OAuthRefreshToken.DoesNotExist:
                raise InvalidGrantError(
                    description="This application's access was revoked; re-authorize.",
                    request=request,
                )
            # An empty list means unrestricted, so a token whose last team was removed meanwhile
            # must end here rather than mint tokens that reach every team.
            if was_restricted and not (
                presented_refresh_token.scoped_teams or presented_refresh_token.scoped_organizations
            ):
                raise InvalidGrantError(
                    description="This application's access was revoked; re-authorize.",
                    request=request,
                )
            return super().save_bearer_token(token, request, *args, **kwargs)

    def _save_bearer_token(self, token, request, *args, **kwargs):
        """
        Insert a new access_token row per non-rotating refresh instead of
        overwriting the previous one. Upstream's non-rotating branch
        SELECT FOR UPDATEs and writes over a single AccessToken row, so
        concurrent refreshes for the same RT corrupt each others' response
        bodies (the losing writers return a token whose DB row was just
        overwritten by the winner, then upstream's post-grant
        ``objects.get(token_checksum=...)`` misses and 500s).

        ``OAuthAccessToken.source_refresh_token`` is OneToOne, so only the
        original ``authorization_code``-issued AT keeps the back-reference;
        refresh-issued rows pass ``source_refresh_token=None`` and stay
        addressable by token / token_checksum.

        The RT's own ``access_token`` link moves to the new row. The daily
        cleanup job deletes an RT by the expiry of its linked AT, and DOT reads
        the next refresh's scopes from that AT, so a link left on the
        authorization-code AT would delete a refresh token that is still in use.
        The previous AT stays valid until it expires, and the cleanup job then
        deletes it as a standalone token.
        """
        refresh_token_code = token.get("refresh_token")
        refresh_token_instance = getattr(request, "refresh_token_instance", None)

        is_non_rotating_refresh = (
            refresh_token_code
            and not self.rotate_refresh_token(request)
            and isinstance(refresh_token_instance, OAuthRefreshToken)
        )
        if not is_non_rotating_refresh:
            return super()._save_bearer_token(token, request, *args, **kwargs)

        assert isinstance(refresh_token_instance, OAuthRefreshToken)

        if "scope" not in token:
            raise FatalClientError("Failed to renew access token: missing scope")

        expires = timezone.now() + timedelta(
            seconds=token.get("expires_in", oauth2_settings.ACCESS_TOKEN_EXPIRE_SECONDS),
        )

        access_token = self._create_access_token(
            expires,
            request,
            token,
            source_refresh_token=None,
            scope_source_refresh_token=refresh_token_instance,
        )
        OAuthRefreshToken.objects.filter(pk=refresh_token_instance.pk).update(access_token=access_token)
        logger.info(
            "oauth_non_rotating_refresh_inserted",
            client_id_prefix=str(getattr(request.client, "client_id", "")[:8]),
            refresh_token_id=str(refresh_token_instance.pk),
        )

    def validate_refresh_token(self, refresh_token, client, request, *args, **kwargs):
        """Fork of django-oauth-toolkit 3.2.x ``OAuth2Validator.validate_refresh_token``
        with the reuse-protection family sweep made set-based.

        Upstream revokes the compromised family one row at a time (``related_rt.revoke()``
        per member). Each row costs a ``SELECT ... FOR UPDATE`` plus access-token cleanup,
        even when already revoked, and a rotating session grows its family by one row per
        refresh, so a long-lived client that keeps re-presenting a stale token turns every
        ``/oauth/token`` request into hundreds of serial row-locking queries.

        Everything here is upstream line for line except the blocks marked
        "PostHog:" below. ``test_oauth_validator_fork.py`` pins the upstream sources this
        fork was taken from, so a django-oauth-toolkit upgrade that touches any of them
        fails CI until this method is re-reviewed against the new upstream. Known hazards
        when moving to 3.4+: refresh tokens are looked up by SHA-256 ``token_checksum``
        there (the ``token`` column loses its unique index and is blank under
        hashed-at-rest storage, so the ``token=`` filter below would lose its index or
        match nothing), and ``request.refresh_token`` must become the raw presented token
        rather than ``rt.token``.
        """
        # PostHog: upstream looks the token up by value alone and compares the client only after
        # the reuse sweep, so any client holding a rotated token could revoke a family issued to
        # another client. Binding the lookup to the client first gives a mismatch the ordinary
        # invalid_grant without touching the family.
        if client is None:
            return False
        rt = (
            OAuthRefreshToken.objects.filter(token=refresh_token, application_id=client.pk)
            .select_related("access_token")
            .first()
        )

        if not rt:
            return False

        if rt.revoked is not None and rt.revoked <= timezone.now() - timedelta(
            seconds=oauth2_settings.REFRESH_TOKEN_GRACE_PERIOD_SECONDS
        ):
            if oauth2_settings.REFRESH_TOKEN_REUSE_PROTECTION and rt.token_family:
                # PostHog: upstream loops `related_rt.revoke()` over the whole family
                # here. This batched sweep is the reason the method is forked.
                revoke_oauth_token_family(rt)
            return False

        # Upstream verbatim: attach the validated token for get_original_scopes and
        # save_bearer_token, which read request.refresh_token_instance.
        request.user = rt.user
        request.refresh_token = rt.token
        request.refresh_token_instance = rt

        return True

    def revoke_token(self, token, token_type_hint, request, *args, **kwargs):
        """
        Sweep the full ``(user, application)`` access-token family when a
        non-rotating refresh token is revoked via RFC 7009.

        Upstream's ``RefreshToken.revoke()`` only deletes the AT linked via the
        OneToOne ``RefreshToken.access_token`` FK. Refresh-issued rows from our
        non-rotating ``_save_bearer_token`` branch carry
        ``source_refresh_token=None`` so they would survive that path and stay
        valid until expiry. ``revoke_oauth_session`` deletes by
        ``(user, application)``, which is the same semantics the UI revoke flow
        in ``connected_apps`` uses.

        ``token_type_hint`` is OPTIONAL per RFC 7009 §2.1 and the server MUST
        fall back to searching all token types when the hint doesn't locate the
        token. We always probe the refresh-token table so the sweep fires for
        omitted, ``refresh_token``, and (incorrect) ``access_token`` hints
        alike; a single indexed lookup is cheap and the cost of getting this
        wrong is leaving compromised tokens valid.

        A token issued to a different application is left untouched, for every
        client and both token types (RFC 7009 §2.1: the server verifies the
        token was issued to the requesting client). Upstream revokes any token
        it finds by value, so without this check a client that learned another
        app's token could end that app's session. The request still gets a 200,
        the same response as an unknown token, so the endpoint does not tell a
        caller whether a token value is live for some other client.
        """
        rt = OAuthRefreshToken.objects.filter(token=token).first()
        presented = rt or OAuthAccessToken.objects.filter(token=token).first()
        requesting_application_id = getattr(request.client, "pk", None)
        if presented is not None and presented.application_id != requesting_application_id:
            logger.warning(
                "oauth_revoke_token_client_mismatch",
                client_id_prefix=str(getattr(request.client, "client_id", ""))[:8],
                token_type="refresh_token" if rt else "access_token",
            )
            return
        # A rotating family holds every access token of one login, so revoking it ends only that
        # login. A token already rotated away still ends its family: during the grace period it can
        # still refresh.
        dynamic_or_device = self._is_dynamic_client(request) or self._is_device_client(request)
        if rt and dynamic_or_device and self.rotate_refresh_token(request):
            revoke_oauth_refresh_family(rt)
            return
        # A non-rotating token can't be traced to its access tokens, so the whole connection goes.
        if rt and rt.revoked is None and self._is_dynamic_client(request):
            revoke_oauth_session(refresh_token=rt)
            return
        return super().revoke_token(token, token_type_hint, request, *args, **kwargs)

    def get_additional_claims(self):
        """Takes no request argument because django-oauth-toolkit derives `claims_supported`
        only from a request-agnostic override (`_get_additional_claims_is_request_agnostic`).
        """
        return dict(OIDC_CLAIMS)

    def _sessions_revoked_at(self, application_id: uuid.UUID) -> datetime | None:
        return OAuthApplication.objects.filter(pk=application_id).values_list("sessions_revoked_at", flat=True).first()

    def _reject_refresh_racing_revoke(self, request, source_refresh_token):
        """Reject a refresh that races an app-wide session revoke.

        DOT validates the refresh token in autocommit, before `save_bearer_token` opens the
        transaction that locks the row, so a refresh that already passed validation can reach
        here after `revoke_application_sessions` committed. This runs inside that transaction,
        so re-reading `sessions_revoked_at` sees the committed revoke: if the presented refresh
        token predates it, the bulk revoke missed the tokens we're about to mint, so reject and
        force re-authorization. The token's own `revoked` flag can't be used here — DOT sets it
        on every rotation, so it doesn't distinguish an admin revoke from a normal refresh.
        """
        revoked_at = self._sessions_revoked_at(source_refresh_token.application_id)
        if revoked_at is not None and source_refresh_token.created < revoked_at:
            raise InvalidGrantError(
                description="Application sessions were revoked; re-authorize.",
                request=request,
            )

    def _reject_code_exchange_racing_revoke(self, request):
        """Reject an authorization-code exchange that races an app-wide session revoke.

        Same race as `_reject_refresh_racing_revoke`, on the code path: oauthlib validates the
        grant in autocommit before `save_bearer_token` opens its transaction, so the revoke can
        commit in between and the exchange would mint tokens that postdate `sessions_revoked_at`
        and survive every later refresh. Unlike the refresh path, where DOT's `select_for_update`
        on the refresh-token row serializes the mint against the revoke's bulk update, nothing
        locks the grant — so take the row lock here. If the revoke committed first, the grant is
        gone (`revoke_application_sessions` deletes grants before sweeping tokens) or predates
        the stamp; if the mint wins the lock, the revoke blocks on its grant delete and its token
        sweep re-snapshots after our commit, catching the tokens minted here.
        """
        if getattr(request, "grant_type", None) != "authorization_code":
            return
        grant_created = (
            OAuthGrant.objects.select_for_update()
            .filter(code=request.code, application=request.client)
            .values_list("created", flat=True)
            .first()
        )
        revoked_at = self._sessions_revoked_at(request.client.pk)
        if revoked_at is not None and (grant_created is None or grant_created < revoked_at):
            raise InvalidGrantError(
                description="Application sessions were revoked; re-authorize.",
                request=request,
            )

    def _create_access_token(
        self,
        expires,
        request,
        token,
        source_refresh_token=None,
        scope_source_refresh_token=None,
    ):
        # A refresh reaches here with the presented token in either ``source_refresh_token``
        # (rotating) or ``scope_source_refresh_token`` (non-rotating, where the OneToOne FK is
        # left null so sibling rows stay addressable) — both must be checked against an app-wide
        # revoke, or a non-rotating refresh could race the revoke and mint a surviving token.
        # Only a true authorization-code exchange reaches here with neither.
        refresh_token = source_refresh_token or scope_source_refresh_token
        if refresh_token is not None:
            self._reject_refresh_racing_revoke(request, refresh_token)
        else:
            self._reject_code_exchange_racing_revoke(request)
        id_token = token.get("id_token", None)
        if id_token:
            id_token = self._load_id_token(id_token)

        # ``scope_source_refresh_token`` lets the caller inherit scopes from a
        # refresh_token without taking the OneToOne ``source_refresh_token`` FK
        # (needed by the non-rotating refresh path, where multiple rows share
        # one RT but only the original can hold the back-reference).
        scope_refresh_token = scope_source_refresh_token or source_refresh_token
        scoped_teams, scoped_organizations = self._get_scoped_teams_and_organizations(
            request, access_token=None, grant=None, refresh_token=scope_refresh_token
        )

        return OAuthAccessToken.objects.create(
            user=request.user,
            scope=token.get("scope", None),
            expires=expires,
            token=token.get("access_token", None),
            id_token=id_token,
            application=request.client,
            source_refresh_token=source_refresh_token,
            scoped_teams=scoped_teams,
            scoped_organizations=scoped_organizations,
            impersonated_by_id=self._get_impersonator_id(request, refresh_token=source_refresh_token),
        )

    def _create_authorization_code(self, request, code, expires=None):
        scoped_teams, scoped_organizations = self._get_scoped_teams_and_organizations(
            request, access_token=None, grant=None, refresh_token=None
        )

        if not expires:
            expires = timezone.now() + timedelta(seconds=cast(int, oauth2_settings.AUTHORIZATION_CODE_EXPIRE_SECONDS))
        return OAuthGrant.objects.create(
            application=request.client,
            user=request.user,
            code=code.get("code", None),
            expires=expires,
            redirect_uri=request.redirect_uri,
            scope=" ".join(request.scopes),
            code_challenge=request.code_challenge or "",
            code_challenge_method=request.code_challenge_method or "",
            nonce=request.nonce or "",
            claims=json.dumps(request.claims or {}),
            scoped_teams=scoped_teams,
            scoped_organizations=scoped_organizations,
            impersonated_by_id=self._get_impersonator_id(request),
        )

    def _create_refresh_token(self, request, refresh_token_code, access_token, previous_refresh_token):
        if previous_refresh_token:
            token_family = previous_refresh_token.token_family
        else:
            token_family = uuid.uuid4()

        scoped_teams, scoped_organizations = self._get_scoped_teams_and_organizations(
            request, access_token=None, grant=None, refresh_token=previous_refresh_token
        )

        return OAuthRefreshToken.objects.create(
            user=request.user,
            token=refresh_token_code,
            application=request.client,
            access_token=access_token,
            token_family=token_family,
            scoped_teams=scoped_teams,
            scoped_organizations=scoped_organizations,
            # access_token already has impersonated_by computed via _create_access_token above —
            # propagate it so the refresh token is revoked alongside its access token.
            impersonated_by_id=access_token.impersonated_by_id if access_token else None,
        )

    def _get_impersonator_id(self, request, refresh_token: OAuthRefreshToken | None = None):
        """Resolve the impersonator (staff user) that should be tagged on a newly-minted token.

        Priority:
        1. An explicit attribute set from server-side credentials during `/oauth/authorize`.
        2. The previous refresh token (token rotation inherits the tag).
        3. The authorization code grant referenced during a code exchange at `/oauth/token`.

        Returns the staff user's id, or None if not impersonator-issued.
        """
        # oauthlib exposes body and query parameters as missing attributes. Only an
        # attribute explicitly set by the authorization view can override stored tags.
        if "impersonated_by_id" in request.__dict__:
            return request.__dict__["impersonated_by_id"]

        if refresh_token is not None:
            return refresh_token.impersonated_by_id

        # Code-exchange path: look up the grant via the `code` body param (same pattern
        # as `_get_scoped_teams_and_organizations`). `save_bearer_token` triggers up to
        # three calls per code exchange (`_get_token_expires_in`,
        # `_should_skip_refresh_token`, `_create_access_token`), so the grant lookup is
        # memoized on the oauthlib request.
        cached = request.__dict__.get("_posthog_impersonator_id", _IMPERSONATOR_CACHE_UNSET)
        if cached is not _IMPERSONATOR_CACHE_UNSET:
            return cached

        resolved: int | None = None
        if getattr(request, "grant_type", None) == "authorization_code" and request.decoded_body:
            try:
                code = dict(request.decoded_body).get("code", None)
                if code:
                    grant = OAuthGrant.objects.only("impersonated_by_id").get(code=code)
                    resolved = grant.impersonated_by_id
            except OAuthGrant.DoesNotExist:
                pass

        request._posthog_impersonator_id = resolved
        return resolved

    def _get_scoped_teams_and_organizations(
        self,
        request,
        access_token: OAuthAccessToken | None,
        grant: OAuthGrant | None = None,
        refresh_token: OAuthRefreshToken | None = None,
    ):
        scoped_teams = None
        scoped_organizations = None

        # oauthlib resolves missing attributes from URL parameters, so only explicit
        # attributes set by the authorization view can supply consent scoping.
        if "scoped_teams" in request.__dict__ and "scoped_organizations" in request.__dict__:
            scoped_teams = request.__dict__["scoped_teams"]
            scoped_organizations = request.__dict__["scoped_organizations"]
        elif access_token:
            scoped_teams = access_token.scoped_teams
            scoped_organizations = access_token.scoped_organizations
        elif refresh_token:
            scoped_teams = refresh_token.scoped_teams
            scoped_organizations = refresh_token.scoped_organizations
        elif grant:
            scoped_teams = grant.scoped_teams
            scoped_organizations = grant.scoped_organizations

        # Only fall back to the authorization code when no other scope source exists,
        # so a `code` param injected into a refresh request cannot escalate scopes.
        if scoped_teams is None and scoped_organizations is None and request.decoded_body:
            try:
                code = dict(request.decoded_body).get("code", None)
                if code:
                    code_grant = OAuthGrant.objects.get(code=code)
                    scoped_teams = code_grant.scoped_teams
                    scoped_organizations = code_grant.scoped_organizations
            except OAuthGrant.DoesNotExist:
                pass

        # Only raise when we have no scope information at all. A token scoped to just
        # teams or just organizations is valid — we treat `None` and `[]` as equivalent.
        if scoped_teams is None and scoped_organizations is None:
            raise OAuthToolkitError("Unable to find scoped_teams or scoped_organizations")

        if scoped_teams is not None and (
            not isinstance(scoped_teams, list) or any(type(team_id) is not int for team_id in scoped_teams)
        ):
            raise OAuthToolkitError("Invalid scoped_teams")
        if scoped_organizations is not None and (
            not isinstance(scoped_organizations, list)
            or any(
                not isinstance(org_id, str) or not self._is_valid_organization_uuid(org_id)
                for org_id in scoped_organizations
            )
        ):
            raise OAuthToolkitError("Invalid scoped_organizations")

        return scoped_teams, scoped_organizations

    @staticmethod
    def _is_valid_organization_uuid(value: str) -> bool:
        try:
            return str(uuid.UUID(value)) == value
        except ValueError:
            return False


def _pending_connection_for_request(request) -> PendingOAuthConnection | None:
    """Public metadata of the application an unauthenticated authorize request names.

    The application row is the source when it exists. A CIMD client seen for the first time
    has no row yet, because the validator creates it after login, so the host of its
    client_id URL stands in for the name until then. Any other unknown client_id yields
    nothing, since the request fails after login anyway. The return host is taken only from
    a redirect URI the application registered, never from the raw query.
    """
    client_id = request.GET.get("client_id")
    if not client_id:
        return None

    application = (
        OAuthApplication.objects.only("name", "client_id", "logo_uri", "redirect_uris")
        .filter(client_id=client_id)
        .first()
    )
    if application is None:
        if not is_cimd_client_id(client_id):
            return None
        return PendingOAuthConnection(client_name=urlparse(client_id).hostname or client_id, client_id=client_id)

    redirect_host: str | None = None
    redirect_uri = request.GET.get("redirect_uri")
    if redirect_uri and application.redirect_uri_allowed(redirect_uri):
        parsed_redirect = urlparse(redirect_uri)
        if parsed_redirect.scheme in ("http", "https"):
            redirect_host = parsed_redirect.hostname

    return PendingOAuthConnection(
        client_name=application.name,
        client_id=application.client_id,
        logo_uri=application.logo_uri or None,
        redirect_host=redirect_host,
    )


def login_required_with_pending_connection(
    connection_for_request: Callable[[HttpRequest], PendingOAuthConnection | None],
):
    """`login_required` that also sets the pending-connection cookie on the login redirect,
    so the login, signup and verification screens can name the application."""

    def decorator(view):
        base_handler = login_required(view)

        @wraps(view)
        def handler(request, *args, **kwargs):
            response = base_handler(request, *args, **kwargs)
            is_login_redirect = response.status_code == 302 and getattr(response, "url", "").startswith(
                settings.LOGIN_URL
            )
            if is_login_redirect:
                connection = connection_for_request(request)
                if connection is not None:
                    set_pending_oauth_connection_cookie(request, response, connection)
            return response

        return handler

    return decorator


def cimd_creation_throttled(request, view, client_id: str) -> bool:
    """Whether creating an application for an unseen CIMD client_id is over its rate limit.

    Checked on the view, not in the OAuthValidator, because the validator only receives an
    oauthlib Request, which lacks request.META for IP extraction."""
    if not is_cimd_client_id(client_id) or OAuthApplication.objects.filter(client_id=client_id).exists():
        return False
    for throttle_cls in CIMD_THROTTLE_CLASSES:
        throttle = throttle_cls()
        if not throttle.allow_request(request, view=view):
            logger.warning("cimd_rate_limited", client_id=client_id, scope=throttle.scope, wait=throttle.wait())
            return True
    return False


def authenticated_oauth_client(view, request, *, resolve_cimd: bool = False) -> OAuthApplication | None:
    """The application the request's client credentials verify as, or None.

    The identity is the application the validator bound during verification. Request fields
    are not trusted for it: an `Authorization: Basic` header or a `client_id` param can name
    any client without proving anything.

    `resolve_cimd` covers a CIMD client presenting credentials before it ever authorized, so
    it has no row yet. Its document is fetched first, so its assertion can be verified against
    the keys the document publishes."""
    core = view.get_oauthlib_core()
    uri, http_method, body, headers = core._extract_params(request)
    oauth_request = OauthlibRequest(uri, http_method, body, headers)
    validator = core.server.request_validator
    if resolve_cimd:
        # RFC 7523 lets a private_key_jwt client omit client_id and name itself in the assertion.
        resolved_assertion = OAuthValidator._resolve_request_assertion(oauth_request)
        client_id = resolved_assertion.client_id if resolved_assertion else request.POST.get("client_id") or ""
        if cimd_creation_throttled(request, view, client_id):
            return None
        if is_cimd_client_id(client_id) and not validator.validate_client_id(client_id, oauth_request):
            return None
    try:
        if not validator.authenticate_client(oauth_request):
            return None
    except InvalidClientError:
        return None
    return oauth_request.client


class OAuthAuthorizationView(OAuthLibMixin, APIView):
    """
    This view handles incoming requests to /authorize.

    A GET request to /authorize validates the request and decides if it should:
        a) Redirect to the redirect_uri with error parameters
        b) Show an error state (e.g. when no redirect_uri is available)
        c) Show an authorize page

    A POST request is made to /authorize with allow=True if the user authorizes the request and allow=False otherwise.
    This returns a redirect_uri in it's response body to redirect the user to. In a successful flow, this will include a code
    parameter. In a failed flow, this will include error paramaters.
    """

    permission_classes = [IsAuthenticated]
    authentication_classes = [SessionAuthentication]

    server_class = oauth2_settings.OAUTH2_SERVER_CLASS
    validator_class = oauth2_settings.OAUTH2_VALIDATOR_CLASS

    def get_permissions(self):
        if self.request.method == "POST":
            return [IsAuthenticated()]
        return []

    @staticmethod
    def _registration_type(application: OAuthApplication) -> str:
        return _registration_type(application)

    @staticmethod
    def _capture_authorization_granted(
        request,
        application: OAuthApplication,
        requested_scopes: str,
        grant_path: str,
        redirect_uri: str,
    ) -> None:
        """Closes the funnel opened by `oauth_authorization_requested`. Every path that
        mints an authorization code reports here — `grant_path` separates the consent
        screen from the two that bypass it (first-party apps, auto-approval) — so a
        client that completes authorization and then fails downstream is distinguishable
        from one that never got past `/authorize`.

        Scopes and scoping dimensions are read back from the minted grant (via the code
        in `redirect_uri`) rather than from the request, so the event reports what was
        actually stored: `validate_scopes` clamps out-of-ceiling scopes (and `*`) to the
        app's ceiling, and the first-party path injects scoped organizations after the
        request is parsed, so the request-side values drift from the grant on both
        paths."""
        grant = None
        codes = parse_qs(urlparse(redirect_uri).query).get("code")
        if codes:
            grant = (
                OAuthGrant.objects.filter(code=codes[0]).only("scope", "scoped_organizations", "scoped_teams").first()
            )
        granted_scopes = (grant.scope if grant else requested_scopes) or ""
        organization = request.user.organization
        posthoganalytics.capture(
            distinct_id=str(request.user.distinct_id),
            event="oauth_authorization_granted",
            properties={
                **_oauth_app_event_properties(application),
                "grant_path": grant_path,
                "granted_scopes": granted_scopes,
                "granted_scope_count": len(granted_scopes.split()),
                "has_scoped_organizations": bool(grant.scoped_organizations) if grant else False,
                "has_scoped_teams": bool(grant.scoped_teams) if grant else False,
                **(get_region_info() or {}),
            },
            groups={"organization": str(organization.id)} if organization is not None else None,
        )

    def _capture_scopes_clamped(self, request, application: OAuthApplication, submitted_scope: str) -> None:
        """Report scopes `validate_scopes` dropped from an issued grant.

        Called at each point a grant is actually minted rather than when the request
        arrives, so an abandoned or denied authorization is not counted. Since
        `/authorize` no longer fails on scope grounds, this is the only signal that a
        client is asking for scopes it cannot have. `*` is excluded because
        `oauth_wildcard_scopes_narrowed` already owns that case.

        Both counts derive from `submitted_scope`, the set the grant was minted from,
        so `granted_scope_count` is what the token carries rather than what was asked
        for.
        """
        submitted = submitted_scope.split()
        dropped_scopes = [
            scope
            for scope in scopes_outside_ceiling(
                submitted,
                application.ceiling_scopes,
                allow_wildcard_under_empty_ceiling=not application.is_self_registered,
            )
            if scope != "*"
        ]
        if not dropped_scopes:
            return

        granted = clamp_scopes_to_ceiling(
            submitted,
            application.ceiling_scopes,
            allow_wildcard_under_empty_ceiling=not application.is_self_registered,
        )
        posthoganalytics.capture(
            distinct_id=str(request.user.distinct_id),
            event="oauth_scopes_clamped",
            properties={
                "client_name": application.name,
                "app_id": str(application.pk),
                "registration_type": self._registration_type(application),
                "is_verified": application.is_verified,
                "is_first_party": application.is_first_party,
                "dropped_scopes": dropped_scopes,
                "granted_scope_count": len(granted),
                **(get_region_info() or {}),
            },
        )

    @method_decorator(login_required_with_pending_connection(_pending_connection_for_request))
    def get(self, request, *args, **kwargs):
        # Rate-limit new CIMD application creation by IP.
        if cimd_creation_throttled(request, self, request.query_params.get("client_id") or ""):
            return Response(
                {
                    "error": "invalid_client",
                    "error_description": "Too many new client registrations. Try again later.",
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            scopes, credentials = self.validate_authorization_request(request)
        except OAuthToolkitError as error:
            # Try to resolve the application so error redirects can use its allowed schemes
            # (e.g. vscode:// or other custom schemes registered by the client)
            error_application = None
            client_id = request.query_params.get("client_id")
            if client_id:
                try:
                    error_application = OAuthApplication.objects.get(client_id=client_id)
                except OAuthApplication.DoesNotExist:
                    pass
            return self.error_response(error, application=error_application, state=request.query_params.get("state"))

        # Handle login prompt
        if request.query_params.get("prompt") == "login":
            return Response({"error": "login_required"}, status=status.HTTP_401_UNAUTHORIZED)

        # Get application and scope details
        try:
            application = OAuthApplication.objects.get(client_id=credentials["client_id"])
        except OAuthApplication.DoesNotExist:
            return Response(
                {
                    "error": "invalid_request",
                    "error_description": unknown_client_id_description(credentials["client_id"]),
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        requested_scope_tokens = translate_renamed_scopes((request.query_params.get("scope") or "").split())
        scope_was_truncated = is_truncated_scope_request(requested_scope_tokens)

        # `validate_scopes` clamps a request whose every resource token is unknown down to
        # nothing. That is a valid outcome for a token, but not for a consent screen: the
        # screen shows no permissions, and its Authorize button posts a blank scope the
        # POST rejects. Resolve such a request the way an omitted scope resolves instead.
        # A client sends one by accident when it builds the URL from an unsubstituted
        # scope placeholder, so every token arrives as junk.
        requested_resource_tokens = set(requested_scope_tokens) - ALWAYS_ALLOWED_SCOPES
        nothing_grantable = bool(requested_resource_tokens) and not (set(scopes) - ALWAYS_ALLOWED_SCOPES)
        if nothing_grantable:
            scopes = sorted(effective_ceiling(application.ceiling_scopes) | ALWAYS_ALLOWED_SCOPES)

        scopes_were_defaulted = not requested_scope_tokens or scope_was_truncated or nothing_grantable

        # Track OAuth authorization attempts with the authenticated user
        registration_type = self._registration_type(application)
        posthoganalytics.capture(
            distinct_id=str(request.user.distinct_id),
            event="oauth_authorization_requested",
            properties={
                **_oauth_app_event_properties(application),
                "requested_scope_count": len(requested_scope_tokens),
                "has_resource": bool(request.query_params.get("resource")),
                "scope_was_truncated": scope_was_truncated,
                "nothing_grantable": nothing_grantable,
            },
        )

        # `validate_scopes` narrows a `*` request to the app's ceiling instead of rejecting it
        # (see `wildcard_is_narrowed`); track that volume so `*` can be retired once it drains.
        wildcard_is_narrowed = resolve_ceiling(application.ceiling_scopes) is not None or application.is_self_registered
        if "*" in requested_scope_tokens and wildcard_is_narrowed:
            posthoganalytics.capture(
                distinct_id=str(request.user.distinct_id),
                event="oauth_wildcard_scopes_narrowed",
                properties={
                    "client_name": application.name,
                    "app_id": str(application.pk),
                    "registration_type": registration_type,
                    "is_verified": application.is_verified,
                    "is_first_party": application.is_first_party,
                    "narrowed_scope_count": len(scopes),
                    **(get_region_info() or {}),
                },
            )

        impersonator_id = _impersonator_id_for_request(request)
        credentials["impersonated_by_id"] = impersonator_id

        # Before the first-party and auto-approval paths: this grant is always shown to the person.
        if requests_ema_issuer(scopes):
            return self._ema_issuer_consent(request, application, impersonator_id)

        required_resource_scopes = {scope for scope in application.required_scopes if ":" in scope}
        resource = request.query_params.get("resource")
        step_up_grant = None
        if application.supports_step_up and resource and is_trusted_posthog_mcp_resource(resource):
            step_up_grant = resolve_step_up_grant(
                requested=scopes,
                application=application,
                user_id=request.user.id,
                required=required_resource_scopes,
            )
            scopes = step_up_grant.scopes

        scope_str = " ".join(scopes)
        if is_read_only_impersonation(request):
            scope_str = downgrade_scopes_to_read_only(scope_str)

        # First-party apps skip consent screen entirely
        if application.is_first_party:
            if block := _impersonation_ai_processing_block(request):
                return block
            if block := _gateway_blocklist_block(request, scope_str.split()):
                return block
            try:
                org_ids = request.user.organizations.values_list("id", flat=True)
                credentials["scoped_organizations"] = [str(org_id) for org_id in org_ids]
                credentials["scoped_teams"] = []
                enforce_credential_ip_restrictions(
                    request, credentials["scoped_organizations"], credentials["scoped_teams"]
                )
                enforce_credential_two_factor(request, credentials["scoped_organizations"], credentials["scoped_teams"])
                if not request_allows_sensitive_action(request):
                    return self._reauthentication_required(request, application, "first_party")

                uri, headers, body, status_code = self.create_authorization_response(
                    request=request, scopes=scope_str, credentials=credentials, allow=True
                )
                self._capture_scopes_clamped(request, application, scope_str)
                self._capture_authorization_granted(request, application, scope_str, "first_party", uri)
                return self._redirect_and_finish_connection(request, uri, application)
            except OAuthToolkitError as error:
                return self.error_response(error, application, state=request.query_params.get("state"))

        # Check for auto-approval. Skipped when the request omits a required scope:
        # auto-approving would mint a grant below the app's required floor, so fall
        # through to the consent screen, which displays and grants the full required set.
        if request.query_params.get(
            "approval_prompt", oauth2_settings.REQUEST_APPROVAL_PROMPT
        ) == "auto" and required_resource_scopes <= set(scope_str.split()):
            try:
                tokens = OAuthAccessToken.objects.filter(
                    user=request.user, application=application, expires__gt=timezone.now()
                ).all()

                # `scope_str` already reflects the read-only downgrade applied above (when
                # impersonating), so its split form is the effective set we need to match.
                for token in tokens:
                    if token.allow_scopes(scope_str.split()) and (
                        token.scoped_teams is not None or token.scoped_organizations is not None
                    ):
                        credentials["scoped_teams"] = token.scoped_teams
                        credentials["scoped_organizations"] = token.scoped_organizations
                        enforce_credential_ip_restrictions(
                            request, credentials["scoped_organizations"], credentials["scoped_teams"]
                        )
                        try:
                            enforce_credential_two_factor(
                                request, credentials["scoped_organizations"], credentials["scoped_teams"]
                            )
                        except PermissionDenied:
                            # This page load can't open the app's 2FA prompt. Show the consent screen:
                            # its POST gets the same denial, and the app prompts on it.
                            break
                        # Conservative fallback: check every org the impersonated user belongs to,
                        # not just the existing token's scope. Auto-approval during impersonation
                        # is a near-dead path (those tokens are short-lived, refresh-less, and
                        # revoked on logout), so the broader check isn't worth threading the
                        # matched token's scope through — the precise check lives in the POST path.
                        if block := _impersonation_ai_processing_block(request):
                            return block
                        if block := _gateway_blocklist_block(request, scope_str.split()):
                            return block
                        if not request_allows_sensitive_action(request):
                            return self._reauthentication_required(request, application, "auto_approval")
                        uri, headers, body, status_code = self.create_authorization_response(
                            request=request, scopes=scope_str, credentials=credentials, allow=True
                        )
                        self._capture_scopes_clamped(request, application, scope_str)
                        self._capture_authorization_granted(request, application, scope_str, "auto_approval", uri)
                        return self._redirect_and_finish_connection(request, uri, application)
            except OAuthToolkitError as error:
                return self.error_response(error, application, state=request.query_params.get("state"))

        # The consent screen shows these as granted and not removable, and submits them with the rest.
        already_granted_scopes = step_up_grant.already_granted_scopes if step_up_grant else []
        if already_granted_scopes and is_read_only_impersonation(request):
            already_granted_scopes = downgrade_scopes_to_read_only(" ".join(already_granted_scopes)).split()

        template_context: dict[str, object] = {
            "oauth_application": self._application_page_context(application),
            # What `validate_scopes` resolved this request to, which is the set the grant
            # will carry. The consent screen renders this rather than re-parsing `scope`
            # from the URL, so a request the server defaulted or repaired cannot show the
            # user a narrower list than the token gets.
            "oauth_scope_resolution": {
                "scopes": scope_str.split(),
                "was_defaulted": scopes_were_defaulted,
                **({"already_granted_scopes": already_granted_scopes} if already_granted_scopes else {}),
                **(
                    {
                        "earlier_access": {
                            "scoped_teams": step_up_grant.earlier_access.scoped_teams,
                            "scoped_organizations": step_up_grant.earlier_access.scoped_organizations,
                        }
                    }
                    if step_up_grant and step_up_grant.earlier_access
                    else {}
                ),
            },
        }

        # Scopes cap what the token may do; access rules cap what the user may do. The grant can
        # reach any organization the user belongs to, so when any of them has rules the consent
        # screen says so, because a granted scope can still meet a 403.
        template_context["oauth_consent_access_controls_apply"] = user_organizations_use_access_controls(
            user_id=request.user.id
        )

        if scopes_were_defaulted:
            oauth_mcp_consent = build_oauth_mcp_consent_context(
                request.query_params.get("resource"), scopes=scope_str.split() if step_up_grant else None
            )
            if oauth_mcp_consent is not None:
                template_context["oauth_mcp_consent"] = oauth_mcp_consent

        template_context.update(
            connect_setup_step_context(
                request.user,
                client_id=application.client_id,
                pending_connection_cookie=request.COOKIES.get(PENDING_OAUTH_CONNECTION_COOKIE),
                resource=resource,
                redirect_uri=credentials.get("redirect_uri"),
                impersonated=impersonator_id is not None,
            )
        )

        return render_template("index.html", request, context=template_context)

    @staticmethod
    def _application_page_context(application: OAuthApplication) -> dict[str, object]:
        return {
            "name": application.name,
            "client_id": application.client_id,
            "is_verified": application.is_verified,
            "logo_uri": application.logo_uri,
            "required_scopes": application.required_scopes,
            # The read-only form of a `*` grant, computed from the same ceiling
            # resolution `validate_scopes` enforces — the frontend's scope list
            # drifts from the server's (both over- and under-granting otherwise).
            "wildcard_read_scopes": sorted(
                scope for scope in grantable_ceiling(application.ceiling_scopes) if scope.endswith(":read")
            ),
            # The same resolution `validate_scopes` clamps against, so the consent screen
            # can drop requested scopes the grant will not include instead of promising them.
            "grantable_scopes": sorted(grantable_ceiling(application.ceiling_scopes)),
        }

    def _reauthentication_required(self, request, application: OAuthApplication, grant_path: str) -> HttpResponse:
        """Render the authorize page in its sign-in-again state instead of issuing a code without consent.

        The page reloads this same URL after the re-auth, so the request needs no server-side state to survive it.
        """
        # pinned: analytics event name
        posthoganalytics.capture(
            distinct_id=str(request.user.distinct_id),
            event="oauth_authorization_reauthentication_required",
            properties={
                **_oauth_app_event_properties(application),
                "grant_path": grant_path,
                **(get_region_info() or {}),
            },
        )
        return render_template(
            "index.html",
            request,
            context={
                "oauth_application": self._application_page_context(application),
                "oauth_reauthentication_required": True,
            },
        )

    def _ema_issuer_consent(
        self, request, application: OAuthApplication, impersonator_id: int | None
    ) -> HttpResponse | Response:
        if impersonator_id is not None:
            refused = impersonation_refused()
            return Response(
                {"error": refused.error, "error_description": refused.description},
                status=refused.http_status,
            )
        posthoganalytics.capture(
            distinct_id=str(request.user.distinct_id),
            event="oauth_ema_issuer_consent_shown",
            properties={**_oauth_app_event_properties(application), **(get_region_info() or {})},
        )
        template_context: dict[str, object] = {
            "oauth_application": {
                "name": application.name,
                "client_id": application.client_id,
                "is_verified": application.is_verified,
                "logo_uri": application.logo_uri,
                "required_scopes": [],
                "wildcard_read_scopes": [],
                "grantable_scopes": [EMA_ISSUER_MANAGE_SCOPE],
            },
            "oauth_scope_resolution": {"scopes": [EMA_ISSUER_MANAGE_SCOPE], "was_defaulted": False},
            "oauth_ema_issuer_consent": ema_consent_context(request.user),
        }
        return render_template("index.html", request, context=template_context)

    def post(self, request, *args, **kwargs):
        serializer = OAuthAuthorizationSerializer(data=request.data, context={"user": request.user})

        if not serializer.is_valid():
            client_id = request.data.get("client_id", "unknown")
            logger.warning("oauth_authorize_validation_error", client_id=client_id, errors=serializer.errors)
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

        try:
            application = OAuthApplication.objects.get(client_id=serializer.validated_data["client_id"])
        except OAuthApplication.DoesNotExist:
            logger.warning("oauth_authorize_invalid_client", client_id=serializer.validated_data["client_id"])
            return Response(
                {
                    "error": "invalid_request",
                    "error_description": unknown_client_id_description(serializer.validated_data["client_id"]),
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        credentials = {
            "client_id": serializer.validated_data["client_id"],
            "redirect_uri": serializer.validated_data["redirect_uri"],
            "response_type": serializer.validated_data.get("response_type"),
            "state": serializer.validated_data.get("state"),
            "scoped_organizations": serializer.validated_data.get("scoped_organizations"),
            "scoped_teams": serializer.validated_data.get("scoped_teams"),
            "impersonated_by_id": _impersonator_id_for_request(request),
        }

        # Add optional fields if present
        for field in ["code_challenge", "code_challenge_method", "nonce", "claims"]:
            if serializer.validated_data.get(field):
                credentials[field] = serializer.validated_data[field]

        scopes = serializer.validated_data.get("scope", "")
        if is_read_only_impersonation(request):
            scopes = downgrade_scopes_to_read_only(scopes)

        # The grant outlives this session, so it needs a recent sign-in. Declining stays open.
        if serializer.validated_data["allow"] and not request_allows_sensitive_action(request):
            raise PermissionDenied(
                detail=TimeSensitiveActionPermission.message, code=TimeSensitiveActionPermission.code
            )

        if serializer.validated_data["allow"] and requests_ema_issuer(scopes):
            try:
                ema_organization = validate_ema_grant(
                    request.user,
                    application,
                    serializer.validated_data.get("scoped_organizations") or [],
                    impersonated=_impersonator_id_for_request(request) is not None,
                    access_level=serializer.validated_data.get("access_level"),
                )
                if missing_two_factor_step(request._request, request.user, organization=ema_organization):
                    raise EmaSetupError(
                        "access_denied",
                        "This organization requires two-factor authentication. Set it up or verify it, then try again.",
                        status.HTTP_403_FORBIDDEN,
                    )
            except EmaSetupError as error:
                posthoganalytics.capture(
                    distinct_id=str(request.user.distinct_id),
                    event="oauth_authorization_rejected",
                    properties={
                        "reason": f"ema_issuer_{error.error}",
                        **_oauth_app_event_properties(application),
                        "requested_scopes": scopes,
                        **(get_region_info() or {}),
                    },
                )
                return Response(
                    {"error": error.error, "error_description": error.description}, status=error.http_status
                )

        if serializer.validated_data["allow"]:
            # Required scopes can't be deselected at consent. Compare against the same
            # read-only downgrade applied to the grant, so impersonation doesn't 400.
            # Filtered to resource scopes to mirror the consent UI, which only renders
            # and force-includes `object:action` rows (identity scopes always pass).
            # An EMA grant carries only its own scope, so the app's resource floor does not apply.
            required = (
                set()
                if requests_ema_issuer(scopes)
                else {scope for scope in application.required_scopes if ":" in scope}
            )
            if is_read_only_impersonation(request):
                required = set(downgrade_scopes_to_read_only(" ".join(sorted(required))).split())
            missing_required = required - set(scopes.split())
            if missing_required:
                logger.warning(
                    "oauth_authorize_missing_required_scopes",
                    client_id=serializer.validated_data["client_id"],
                    missing=sorted(missing_required),
                )
                posthoganalytics.capture(
                    distinct_id=str(request.user.distinct_id),
                    event="oauth_authorization_rejected",
                    properties={
                        "reason": "missing_required_scopes",
                        **_oauth_app_event_properties(application),
                        "requested_scopes": scopes,
                        "missing_scopes": sorted(missing_required),
                        **(get_region_info() or {}),
                    },
                )
                return Response(
                    {
                        "error": "invalid_scope",
                        "error_description": "The grant is missing scopes the application requires: "
                        + ", ".join(sorted(missing_required)),
                    },
                    status=status.HTTP_400_BAD_REQUEST,
                )

            enforce_credential_ip_restrictions(
                request, credentials["scoped_organizations"], credentials["scoped_teams"]
            )
            enforce_credential_two_factor(request, credentials["scoped_organizations"], credentials["scoped_teams"])

            if block := _impersonation_ai_processing_block(
                request,
                access_level=serializer.validated_data.get("access_level"),
                scoped_organization_ids=serializer.validated_data.get("scoped_organizations"),
                scoped_team_ids=serializer.validated_data.get("scoped_teams"),
            ):
                return block

            if block := _gateway_blocklist_block(
                request,
                scopes,
                access_level=serializer.validated_data.get("access_level"),
                scoped_organization_ids=serializer.validated_data.get("scoped_organizations"),
                scoped_team_ids=serializer.validated_data.get("scoped_teams"),
            ):
                return block

        try:
            uri, headers, body, status_code = self.create_authorization_response(
                request=request,
                scopes=scopes,
                credentials=credentials,
                allow=serializer.validated_data["allow"],
            )

        except OAuthToolkitError as error:
            logger.warning(
                "oauth_authorize_toolkit_error",
                client_id=serializer.validated_data["client_id"],
                error=str(error),
            )
            # oauthlib signals a declined consent as an `access_denied` error rather than a
            # normal return, so a user saying no arrives here too — reporting that as a
            # rejection would bury real failures under ordinary declines.
            if serializer.validated_data["allow"]:
                posthoganalytics.capture(
                    distinct_id=str(request.user.distinct_id),
                    event="oauth_authorization_rejected",
                    properties={
                        "reason": "toolkit_error",
                        **_oauth_app_event_properties(application),
                        "requested_scopes": scopes,
                        "error": getattr(error.oauthlib_error, "error", None) or "unknown",
                        **(get_region_info() or {}),
                    },
                )
            else:
                posthoganalytics.capture(
                    distinct_id=str(request.user.distinct_id),
                    event="oauth_authorization_denied",
                    properties={
                        **_oauth_app_event_properties(application),
                        "requested_scopes": scopes,
                        **(get_region_info() or {}),
                    },
                )
            response = self.error_response(
                error, application, no_redirect=True, state=serializer.validated_data.get("state")
            )
            clear_pending_oauth_connection_cookie(request, response)
            return response

        logger.debug("Success url for the request: %s", uri)

        redirect = self.redirect(uri, application)

        if serializer.validated_data["allow"]:
            self._capture_scopes_clamped(request, application, scopes)
            self._capture_authorization_granted(request, application, scopes, "consent", uri)

        response = Response({"redirect_to": redirect.url}, status=status.HTTP_200_OK)
        clear_pending_oauth_connection_cookie(request, response)
        return response

    def _redirect_and_finish_connection(self, request, uri: str, application: OAuthApplication) -> HttpResponse:
        response = self.redirect(uri, application)
        clear_pending_oauth_connection_cookie(request, response)
        return response

    def redirect(self, redirect_to, application: OAuthApplication | None):
        if application is None:
            # The application can be None in case of an error during app validation.
            # Intentionally use stricter fallback (only http/https) since we can't verify
            # what schemes were pre-registered without a valid application.
            allowed_schemes = ["http", "https"]
        else:
            allowed_schemes = application.get_allowed_schemes()

        return OAuth2ResponseRedirect(redirect_to, allowed_schemes)

    def error_response(self, error, application, no_redirect=False, **kwargs):
        """
        Handle errors either by redirecting to redirect_uri with a json in the body containing
        error details or providing an error response
        """
        # oauthlib reports every failed client lookup as "Invalid client_id parameter value.",
        # which reads the same whether the client_id is wrong or the app lives in the other
        # region. Replace it before the response is built so the region is named.
        oauthlib_error = getattr(error, "oauthlib_error", None)
        if isinstance(oauthlib_error, InvalidClientIdError):
            # An unknown client_id is fatal, so DOT never redirects it and this description
            # only ever reaches the JSON body.
            client_id = self.request.query_params.get("client_id")
            failure = _cimd_resolution_error.get()
            cimd_error = failure[1] if failure and failure[0] == client_id else None
            if isinstance(cimd_error, CIMDSigningKeyMissingError):
                return Response(
                    {"error": "server_error", "error_description": str(cimd_error)},
                    status=status.HTTP_500_INTERNAL_SERVER_ERROR,
                )
            oauthlib_error.description = unknown_client_id_description(
                client_id, cimd_error=str(cimd_error) if cimd_error else None
            )

        redirect, error_response = super().error_response(error, **kwargs)

        # Surface scope-ceiling rejections so on-call can alert on /authorize failing with invalid_scope.
        if getattr(error_response["error"], "error", None) == "invalid_scope" and application is not None:
            distinct_id = getattr(getattr(self.request, "user", None), "distinct_id", None) or application.client_id
            # invalid_scope only reaches error_response from the GET authorize request, where
            # oauthlib raises it pre-consent (the consent POST returns it as a redirect, not a
            # raise), so the requested scope is always in the query string here.
            requested_scope = self.request.query_params.get("scope") or ""
            rejected_scopes = scopes_outside_ceiling(
                translate_renamed_scopes(requested_scope.split()),
                application.ceiling_scopes,
                allow_wildcard_under_empty_ceiling=True,
            )
            posthoganalytics.capture(
                distinct_id=str(distinct_id),
                event="oauth_authorization_rejected",
                properties={
                    "reason": "invalid_scope",
                    **_oauth_app_event_properties(application),
                    "requested_scopes": requested_scope,
                    "rejected_scopes": rejected_scopes,
                },
            )

        if redirect:
            if no_redirect:
                return Response(
                    {
                        "redirect_to": error_response["url"],
                    },
                    status=status.HTTP_200_OK,
                )
            try:
                return self.redirect(error_response["url"], application)
            except DisallowedRedirect:
                logger.warning(
                    "oauth_disallowed_redirect_scheme",
                    redirect_url=error_response["url"],
                )
                # Fall through to JSON error response below

        return Response(
            {
                "error": error_response["error"].error,
                "error_description": error_response["error"].description,
            },
            status=error_response["error"].status_code,
        )


class OAuthTokenView(TokenView):
    """
    OAuth2 Token endpoint.

    This implements a POST request with the following parameters:
    - grant_type: The type of grant to use. "authorization_code" and "refresh_token" are
      supported by the OAuth 2.0 flow; the ID-JAG (XAA) JWT Bearer grant
      ("urn:ietf:params:oauth:grant-type:jwt-bearer", RFC 7523) is also served here.
    - code: The authorization code received from the /authorize request.
    - redirect_uri: The redirect URI to use - this is the same as the redirect_uri used in the authorization request.
    - code_verifier: The code verifier that was used to generate the code_challenge. The code_challenge is a sha256 hash
    of the code_verifier that was sent in the authorization request.

    RFC 6749 requires x-www-form-urlencoded, but this endpoint also accepts application/json for convenience.

    The RFC 8628 device code grant ("urn:ietf:params:oauth:grant-type:device_code") is served
    here too: see `posthog.api.oauth.device`.
    """

    @classmethod
    def get_server(cls):
        return cls.get_server_class()(cls.get_validator_class()(), **token_server_kwargs())

    def device_flow_token_response(self, request, device_code, *args, **kwargs):
        return device_token_response(self.create_token_response, request, device_code)

    @staticmethod
    def _request_client_auth_method(request) -> str:
        """Which client-authentication method the token request presented, regardless of
        whether it verified. Stamped onto the funnel events because a client registered for
        multiple acceptable methods (a CIMD private_key_jwt client is registered public yet
        may send assertions) is only readable from what its traffic actually carries: a
        sustained switch from "none" to "client_assertion" is the analytics signal that
        assertion enforcement can be tightened for that client."""
        if request.POST.get("client_assertion"):
            return "client_assertion"
        if request.POST.get("client_secret") or request.headers.get("Authorization", "").startswith("Basic "):
            return "client_secret"
        return "none"

    @staticmethod
    def _capture_token_issued(
        access_token: OAuthAccessToken,
        grant_type: str,
        scoped_organizations: list,
        scoped_teams: list,
        client_auth_method: str | None = None,
    ) -> None:
        """The last step of the authorization funnel. `oauth_authorization_granted` without
        a matching `oauth_token_issued` means the client never redeemed its code."""
        properties: dict = {
            "grant_type": grant_type,
            "granted_scopes": access_token.scope or "",
            "granted_scope_count": len((access_token.scope or "").split()),
            "has_scoped_organizations": bool(scoped_organizations),
            "has_scoped_teams": bool(scoped_teams),
            **({"client_auth_method": client_auth_method} if client_auth_method else {}),
            **(get_region_info() or {}),
        }
        if access_token.application:
            properties.update(_oauth_app_event_properties(access_token.application))
            properties.update(
                _provisioning_signing_properties(
                    access_token.application, signed=client_auth_method == "client_assertion"
                )
            )
        groups: dict[str, str] | None = None
        # `user` is nullable on an access token (client-credentials grants have no
        # resource owner), so fall back to the client id and skip person processing.
        if access_token.user is None:
            properties["$process_person_profile"] = False
            distinct_id = access_token.application.client_id if access_token.application else "unknown"
        else:
            distinct_id = str(access_token.user.distinct_id)
            if access_token.user.current_organization_id is not None:
                groups = {"organization": str(access_token.user.current_organization_id)}
        posthoganalytics.capture(
            distinct_id=distinct_id,
            event="oauth_token_issued",
            properties=properties,
            groups=groups,
        )

    @staticmethod
    def _capture_token_rejected(
        grant_type: str, client_id: str, error: str, client_auth_method: str | None = None
    ) -> None:
        """The token exchange has no authenticated user, so this keys on the client id —
        enough to tell "the client never came back for a token" apart from "it came back
        and we refused", which the authorization events alone cannot distinguish.

        The application lookup is best-effort enrichment: the rejection being reported may
        itself be a database failure, so a lookup error must drop the client identity from
        the event rather than replace the mapped error response with a 500."""
        properties: dict = {
            "grant_type": grant_type,
            "error": error,
            "client_id": client_id,
            # Personless: the client id is not a user, and one person per client would be noise.
            "$process_person_profile": False,
            **({"client_auth_method": client_auth_method} if client_auth_method else {}),
            **(get_region_info() or {}),
        }
        try:
            application = OAuthApplication.objects.get(client_id=client_id)
        except (OAuthApplication.DoesNotExist, DatabaseError):
            pass
        else:
            properties.update(_oauth_app_event_properties(application))
            # A rejected assertion may not have verified, so only unsigned rejections are tagged.
            if client_auth_method != "client_assertion":
                properties.update(_provisioning_signing_properties(application, signed=False))
        posthoganalytics.capture(
            distinct_id=client_id or "unknown",
            event="oauth_token_rejected",
            properties=properties,
        )

    def _handle_jwt_bearer_grant(self, request: HttpRequest) -> JsonResponse:
        """ID-JAG (XAA) JWT Bearer grant (RFC 7523). The XAA spec puts the
        ID-JAG → access-token exchange at the Authorization Server's
        token_endpoint, so it is served from this shared endpoint rather than a
        dedicated one. Verification and minting are delegated to
        `posthog.api.id_jag.issue_access_token`."""
        assertion = request.POST.get("assertion")
        if not assertion or not isinstance(assertion, str):
            self._capture_token_rejected(
                id_jag.JWT_BEARER_GRANT_TYPE, request.POST.get("client_id") or "", "invalid_request"
            )
            return JsonResponse(
                {"error": "invalid_request", "error_description": "assertion is required"},
                status=400,
            )
        if workload_token_exchange.is_workload_authorization_grant(assertion):
            return self._handle_workload_authorization_grant(request, assertion)

        # The ID-JAG draft binds the assertion to the client that presents it and supports the
        # grant for confidential clients only, so a client presenting no credential is refused.
        client = authenticated_oauth_client(self, request, resolve_cimd=True)
        if client is None:
            self._capture_token_rejected(
                id_jag.JWT_BEARER_GRANT_TYPE,
                request.POST.get("client_id") or "",
                "invalid_client",
                self._request_client_auth_method(request),
            )
            return JsonResponse(
                {
                    "error": "invalid_client",
                    "error_description": (
                        "Client authentication failed. The jwt-bearer grant needs a registered client that "
                        "authenticates with a client secret or private_key_jwt."
                    ),
                },
                status=401,
            )

        try:
            issued_access_token = id_jag.issue_access_token(
                assertion, request.POST.get("scope"), client, request.POST.get("resource")
            )
        except id_jag.IdJagError as e:
            logger.info("id_jag_token_rejected", error=e.error_code, description=e.description)
            self._capture_token_rejected(id_jag.JWT_BEARER_GRANT_TYPE, client.client_id, e.error_code)
            return JsonResponse(
                {"error": e.error_code, "error_description": e.description},
                status=e.http_status,
            )

        # Reported alongside the rejection above so this grant type isn't all-failures in
        # the funnel. There is no resource owner to attribute it to, so it stays personless
        # and keyed on the client.
        posthoganalytics.capture(
            distinct_id=client.client_id,
            event="oauth_token_issued",
            properties={
                "grant_type": id_jag.JWT_BEARER_GRANT_TYPE,
                "client_id": client.client_id,
                "granted_scopes": " ".join(issued_access_token.granted_scopes),
                "granted_scope_count": len(issued_access_token.granted_scopes),
                "$process_person_profile": False,
                **(get_region_info() or {}),
            },
        )

        return JsonResponse(
            {
                "access_token": issued_access_token.access_token,
                "token_type": "Bearer",
                "expires_in": issued_access_token.expires_in_seconds,
                "scope": " ".join(issued_access_token.granted_scopes),
            }
        )

    def _handle_workload_authorization_grant(self, request: HttpRequest, assertion: str) -> JsonResponse:
        """A Workload Authorization Grant (jwt-bearer) from an agent platform. Like the token exchange it takes no
        client authentication. It skips the per-IP throttles too: every customer's agents reach PostHog from the
        platform's addresses, and the per-policy budget still applies."""
        grant_type = id_jag.JWT_BEARER_GRANT_TYPE
        try:
            issued = workload_token_exchange.exchange_workload_authorization_grant(
                assertion=assertion,
                resource=request.POST.get("resource") or "",
                scope=request.POST.get("scope") or "",
            )
        except workload_token_exchange.WorkloadExchangeError as e:
            logger.info("workload_authorization_grant_rejected", error_code=e.code.value)
            self._capture_token_rejected(grant_type, "", e.code.value)
            headers = {"Retry-After": str(e.retry_after)} if e.retry_after is not None else None
            return JsonResponse(e.body(), status=e.http_status, headers=headers)
        except (OperationalError, RedisError) as e:
            logger.warning("workload_authorization_grant_unavailable", error=str(e))
            return _temporarily_unavailable_response()

        posthoganalytics.capture(
            distinct_id=f"workload_trust_policy:{issued.policy_id}",
            event="oauth_token_issued",
            properties={
                "grant_type": grant_type,
                "workload_grant": "authorization_grant",
                "granted_scope_count": len(issued.scopes),
                "$process_person_profile": False,
                **(get_region_info() or {}),
            },
        )
        # RFC 6749 section 5.1: a response that carries a token must not be cached.
        return JsonResponse(
            {
                "access_token": issued.access_token,
                "token_type": "Bearer",
                "expires_in": issued.expires_in_seconds,
                "scope": " ".join(issued.scopes),
            },
            headers={"Cache-Control": "no-store", "Pragma": "no-cache"},
        )

    def _handle_token_exchange_grant(self, request) -> JsonResponse:
        """Workload OIDC token exchange (RFC 8693). A workload has no client registration, so the grant takes
        no client authentication: the OIDC token, checked against a trust policy, is the only credential."""
        grant_type = workload_token_exchange.TOKEN_EXCHANGE_GRANT_TYPE
        try:
            # The IP throttles read only `request.META`, which a Django request has too.
            workload_token_exchange.check_exchange_attempts(cast(Request, request), self)
            issued = workload_token_exchange.exchange_workload_token(
                subject_token=request.POST.get("subject_token") or "",
                subject_token_type=request.POST.get("subject_token_type") or "",
                resource=request.POST.get("resource") or "",
            )
        except workload_token_exchange.WorkloadExchangeError as e:
            logger.info("workload_token_exchange_rejected", error_code=e.code.value)
            self._capture_token_rejected(grant_type, "", e.code.value)
            headers = {"Retry-After": str(e.retry_after)} if e.retry_after is not None else None
            return JsonResponse(e.body(), status=e.http_status, headers=headers)
        except (OperationalError, RedisError) as e:
            logger.warning("workload_token_exchange_unavailable", error=str(e))
            return _temporarily_unavailable_response()

        posthoganalytics.capture(
            distinct_id=f"workload_trust_policy:{issued.policy_id}",
            event="oauth_token_issued",
            properties={
                "grant_type": grant_type,
                "granted_scope_count": len(issued.scopes),
                "$process_person_profile": False,
                **(get_region_info() or {}),
            },
        )
        # RFC 6749 section 5.1: a response that carries a token must not be cached.
        return JsonResponse(
            {
                "access_token": issued.access_token,
                "issued_token_type": workload_token_exchange.ISSUED_TOKEN_TYPE,
                "token_type": "Bearer",
                "expires_in": issued.expires_in_seconds,
                "scope": " ".join(issued.scopes),
            },
            headers={"Cache-Control": "no-store", "Pragma": "no-cache"},
        )

    def post(self, request, *args, **kwargs):
        if request.content_type == "application/json" and request.body:
            try:
                json_data = json.loads(request.body)
            except (json.JSONDecodeError, ValueError, RecursionError):
                self._capture_token_rejected("unknown", "", "invalid_request")
                return JsonResponse(
                    {"error": "invalid_request", "error_description": "Invalid JSON payload"},
                    status=400,
                )

            if not isinstance(json_data, dict):
                return JsonResponse(
                    {"error": "invalid_request", "error_description": "JSON payload must be an object"},
                    status=400,
                )

            # Everything downstream (oauthlib, our own logging) treats these as form
            # parameters, so anything that isn't a scalar is rejected here rather than
            # left to blow up as a string operation on a dict or a list.
            request.POST = request.POST.copy()
            for key, value in json_data.items():
                if value is None:
                    continue
                if isinstance(value, dict | list):
                    return JsonResponse(
                        {
                            "error": "invalid_request",
                            "error_description": f"Parameter '{key}' must be a string",
                        },
                        status=400,
                    )
                request.POST[str(key)] = str(value)

        grant_type = request.POST.get("grant_type", "unknown")

        if grant_type == id_jag.JWT_BEARER_GRANT_TYPE:
            return self._handle_jwt_bearer_grant(request)
        if grant_type == workload_token_exchange.TOKEN_EXCHANGE_GRANT_TYPE:
            return self._handle_token_exchange_grant(request)

        # DOT reads `device_code` with a bare subscript, which turns a missing one into a 500.
        if grant_type == DEVICE_CODE_GRANT_TYPE and not request.POST.get("device_code"):
            return JsonResponse(
                {"error": "invalid_request", "error_description": "Missing device_code parameter"}, status=400
            )

        client_id = request.POST.get("client_id", "")
        client_id_prefix = client_id[:8] if client_id else "unknown"
        client_auth_method = self._request_client_auth_method(request)
        redirect_uri = request.POST.get("redirect_uri", "")
        logger.info(
            "oauth_token_request",
            grant_type=grant_type,
            client_id_prefix=client_id_prefix,
            redirect_uri=redirect_uri,
        )

        try:
            response = super().post(request, *args, **kwargs)
        except OAuthAccessToken.DoesNotExist:
            # django-oauth-toolkit's token response path re-reads the access token it
            # just issued; concurrent requests racing on the same authorization code
            # can surface this as DoesNotExist. Map to the standard 400 invalid_grant.
            logger.warning(
                "oauth_token_access_token_missing",
                grant_type=grant_type,
                client_id_prefix=client_id_prefix,
                redirect_uri=redirect_uri,
            )
            self._capture_token_rejected(grant_type, client_id, "invalid_grant", client_auth_method)
            return JsonResponse(
                {
                    "error": "invalid_grant",
                    "error_description": "Authorization code is invalid or has already been used",
                },
                status=400,
            )
        except OperationalError as e:
            # Transient database failures (PgBouncer `query_wait_timeout`, dropped/reset
            # backend connections during client authentication) otherwise bubble up as an
            # unhandled 500 — translate them into a retryable response.
            if not _is_transient_db_error(e):
                raise
            logger.warning(
                "oauth_token_db_pool_pressure",
                grant_type=grant_type,
                client_id_prefix=client_id_prefix,
                redirect_uri=redirect_uri,
                error=str(e),
            )
            self._capture_token_rejected(grant_type, client_id, "temporarily_unavailable", client_auth_method)
            return _temporarily_unavailable_response()
        except RedisError as e:
            # Client authentication reads Redis on the private_key_jwt path (JWKS cache, jti
            # replay cache), so a transient Redis failure otherwise surfaces as an unhandled
            # 500 instead of a retryable response.
            logger.warning(
                "oauth_token_redis_unavailable",
                grant_type=grant_type,
                client_id_prefix=client_id_prefix,
                error=str(e),
            )
            return _temporarily_unavailable_response()

        logger.info(
            "oauth_token_response",
            grant_type=grant_type,
            client_id_prefix=client_id_prefix,
            redirect_uri=redirect_uri,
            status=response.status_code,
        )

        if response.status_code == 200:
            try:
                response_data = json.loads(response.content)
                access_token_value = response_data.get("access_token")

                if access_token_value:
                    access_token = OAuthAccessToken.objects.select_related("application", "user").get(
                        token=access_token_value
                    )
                    scoped_teams = list(access_token.scoped_teams or [])
                    scoped_organizations = list(access_token.scoped_organizations or [])

                    # First-party clients (PostHog Desktop) read scoped_teams from /oauth/token
                    # to populate the project selector. When the app is org-scoped only,
                    # access_token.scoped_teams is empty in the DB by design — derive teams
                    # from scoped_organizations so clients keep working without weakening
                    # the stored token scope. List only the teams the user can access, because
                    # access control can deny an org member some of the org's teams.
                    # TODO(@charlesvien): remove this after a migration period in PostHog Desktop.
                    if (
                        not scoped_teams
                        and scoped_organizations
                        and access_token.application
                        and access_token.application.is_first_party
                        and access_token.user
                    ):
                        candidate_teams = Team.objects.filter(organization_id__in=scoped_organizations).only(
                            "pk", "organization_id", "project_id"
                        )
                        user_permissions = UserPermissions(access_token.user)
                        scoped_teams = sorted(
                            team.pk
                            for team in candidate_teams
                            if user_permissions.team(team).effective_membership_level is not None
                        )

                    response_data["scoped_teams"] = scoped_teams
                    response_data["scoped_organizations"] = scoped_organizations
                    if requests_ema_issuer(access_token.scope):
                        response_data["ema_setup_endpoint"] = ema_setup_endpoint()

                    self._capture_token_issued(
                        access_token, grant_type, scoped_organizations, scoped_teams, client_auth_method
                    )

                    if region_info := get_region_info():
                        response_data.update(region_info)
                    return JsonResponse(response_data)
            except (json.JSONDecodeError, OAuthAccessToken.DoesNotExist) as e:
                logger.warning(f"Error adding scoped fields to token response: {e}")

        # An OAuth2Error raised from save_bearer_token (e.g. the mint-time app-revoke check)
        # escapes oauthlib's validate_token_request try/except and is serialized by DOT's
        # backend handler instead, which ships oauthlib's empty header dict — so the JSON
        # error body lands with Django's default text/html. Restore the RFC 6749 §5.2
        # application/json header so clients (and DRF's test client) can parse the error.
        if response.status_code != 200 and response.get("Content-Type", "").startswith("text/html"):
            try:
                json.loads(response.content)
            except (json.JSONDecodeError, ValueError):
                pass
            else:
                response["Content-Type"] = "application/json"

        # A device client polls until the person approves, so these answers are waiting, not rejections.
        if response.status_code != 200 and _token_error_code(response) not in DEVICE_POLL_WAITING_ERRORS:
            self._capture_token_rejected(grant_type, client_id, _token_error_code(response), client_auth_method)

        return response


class OAuthRevokeTokenView(RevokeTokenView):
    """
    OAuth2 Revoke Token endpoint.

    This endpoint is used to revoke a token. It implements a POST request with the following parameters:
    - token: The token to revoke.
    - token_type_hint(optional): The type of token to revoke - either "access_token" or "refresh_token"
    """

    pass


class ConfidentialClientOnlyOAuthValidator(OAuthValidator):
    """Client-credentials gate that only a confidential client can pass.

    A public client holds no secret to prove, so it must never satisfy an endpoint whose
    only authentication is client credentials. The library does let it: both
    `_authenticate_basic_auth` and `_authenticate_request_body` return True for a public
    client whose request carries `grant_type=urn:ietf:params:oauth:grant-type:device_code`,
    and they do so before reaching `_check_secret`, so the blank-secret guard in
    `verify_client_secret` never runs on that path. `grant_type` is read from the request
    body, so the application's own configured grant does not constrain it.

    Kept separate from `OAuthValidator` because the token endpoint legitimately tolerates a
    public client presenting a secret it then ignores (the grant is bound by PKCE instead).
    """

    def authenticate_client(self, request, *args, **kwargs):
        if not super().authenticate_client(request, *args, **kwargs):
            return False
        return getattr(request.client, "client_type", None) == AbstractApplication.CLIENT_CONFIDENTIAL


def _active_access_token_response(
    *,
    scope: str,
    expires_at: int,
    is_impersonated: bool,
    scoped_teams: list[int],
    scoped_organizations: list[str],
    application: OAuthApplication | None,
    sandbox_task_id: uuid.UUID | None = None,
    supports_step_up: bool = False,
    self_introspecting_user: User | None = None,
    current_context: tuple[str, int] | None = None,
) -> JsonResponse:
    """RFC 7662 response for an active access token, whether it is stored or a signed JWT."""
    data: dict[str, Any] = {
        "active": True,
        "token_type": "access_token",
        # A token stored before a scope rename holds the old name. The MCP server checks scopes
        # from this field, so it gets the names `get_authenticator_scopes` checks against.
        "scope": " ".join(translate_renamed_scopes(scope.split())),
        "is_impersonated": is_impersonated,
        # The MCP server reads this to choose between a 403 insufficient_scope challenge and a
        # tool error when a scope is missing.
        "supports_step_up": supports_step_up,
        "scoped_teams": scoped_teams,
        "scoped_organizations": scoped_organizations,
        "exp": expires_at,
    }
    if application:
        data["client_id"] = application.client_id
        data["client_name"] = application.name
    if self_introspecting_user is not None:
        # Only for self-introspection: a caller with the `introspection` scope can read other
        # users' tokens from the same application.
        data["user_distinct_id"] = self_introspecting_user.distinct_id
        if current_context is not None:
            # A token pinned to one project reports it, not the user's own last-used project.
            data["current_organization_id"], data["current_team_id"] = current_context
        else:
            organization = self_introspecting_user.organization
            team = self_introspecting_user.team
            data["current_organization_id"] = str(organization.id) if organization else None
            data["current_team_id"] = team.id if team else None
    if sandbox_task_id is not None:
        # The policy resolves API routes, which import these views.
        from products.signals.backend.facade.tool_policy import resolve_scout_held_tools  # noqa: PLC0415

        data["sandbox_task_id"] = str(sandbox_task_id)
        # The MCP server hides and refuses every tool outside this list. The API enforces the
        # same list per operation, so a client that ignores it gains nothing.
        held_tools = resolve_scout_held_tools(sandbox_task_id=sandbox_task_id)
        if held_tools is not None:
            data["mcp_allowed_tools"] = sorted(held_tools)
    return JsonResponse(data)


@method_decorator(csrf_exempt, name="dispatch")
@method_decorator(login_not_required, name="dispatch")
class OAuthIntrospectTokenView(ClientProtectedScopedResourceView):
    """
    Implements an endpoint for token introspection based
    on RFC 7662 https://rfc-editor.org/rfc/rfc7662.html

    To access this view the request must pass a OAuth2 Bearer Token
    which is allowed to access the scope `introspection`. Alternatively,
    if a confidential client's client_id and client_secret are provided, the request is
    authenticated using client credentials and does not require the `introspection` scope.

    Either way a caller only sees tokens issued to its own application. The scope
    grants the capability; it does not widen which tokens the capability reaches.

    Self-introspection: An access token can always introspect itself without
    requiring the `introspection` scope. This allows MCP clients to discover
    their own token's scopes and permissions during initialization. Refresh
    tokens cannot self-introspect (they are not usable as Bearer credentials).
    """

    required_scopes = ["introspection"]
    validator_class = ConfidentialClientOnlyOAuthValidator

    def _is_self_introspection(self, request) -> bool:
        """
        Check if the request is an access token introspecting itself.

        Self-introspection only applies to access tokens — refresh tokens cannot
        be used as Bearer tokens per OAuth 2.0, so they never reach this path.
        """
        auth_header = request.headers.get("Authorization", "")
        if not auth_header.startswith("Bearer "):
            return False
        bearer_token = auth_header[7:]

        if request.method == "GET":
            token_to_introspect = request.GET.get("token")
        else:
            token_to_introspect = request.POST.get("token")
            if not token_to_introspect and request.content_type == "application/json" and request.body:
                try:
                    token_to_introspect = json.loads(request.body).get("token")
                except (json.JSONDecodeError, ValueError, RecursionError):
                    pass

        return bool(bearer_token and token_to_introspect and bearer_token == token_to_introspect)

    def verify_request(self, request):
        """
        Allow self-introspection without the introspection scope.

        Per RFC 7662, expired tokens should get {"active": false} rather than
        a 401/403 rejection. We allow self-introspection for any token that
        exists in the database, regardless of expiry. The get_token_response
        method handles returning active: false for expired tokens.
        """
        if self._is_self_introspection(request):
            bearer_token = request.headers.get("Authorization", "")[7:]
            # ID-JAG and workload access tokens have no row to look up; get_token_response verifies them.
            if IDJagAccessTokenAuthentication.is_id_jag_token(
                bearer_token
            ) or WorkloadAccessTokenAuthentication.is_workload_token(bearer_token):
                return True, request
            token_checksum = hashlib.sha256(bearer_token.encode("utf-8")).hexdigest()
            try:
                request.oauth_caller_access_token = OAuthAccessToken.objects.get(token_checksum=token_checksum)
            except OAuthAccessToken.DoesNotExist:
                return False, request
            return True, request

        valid, oauth_request = super().verify_request(request)
        if valid:
            request.oauth_caller_access_token = getattr(oauth_request, "access_token", None)
        return valid, oauth_request

    def authenticate_client(self, request):
        """Authenticate the client and record which application was verified.

        The base mixin returns only a bool and discards the oauthlib request that holds the
        verified ``client``, so the ownership check would otherwise have to re-derive the
        caller's identity from request fields. Those fields lie: an ``Authorization: Basic``
        header or a ``client_id`` body param can name any client without proving anything,
        while authentication may have succeeded through an entirely different credential. The
        only trustworthy identity is the one the validator bound to the request during
        verification, so capture it here for get_token_response to read back.
        """
        client = authenticated_oauth_client(self, request)
        if client is None:
            return False
        request.oauth_authenticated_client = client
        return True

    def _client_credentials_client_id(self, request) -> str | None:
        """The client_id the server verified via client credentials, or None.

        None means the request reached us through the bearer-token path instead (self-
        introspection or the `introspection` scope), where ClientProtectedResourceMixin.dispatch
        sets `resource_owner` rather than authenticating a client. On the client-credentials
        path the identity comes only from the application the validator actually verified (see
        authenticate_client), never from unverified request headers or body params.
        """
        if hasattr(request, "resource_owner"):
            return None

        client = getattr(request, "oauth_authenticated_client", None)
        return client.client_id if client is not None else None

    def _id_jag_token_response(self, request, token_value: str, credential_client_id: str | None) -> JsonResponse:
        """An ID-JAG access token is a signed JWT with no row, so it is read from its verified
        claims. A caller sees it only when the caller is the token itself, or the client the
        token was issued to."""
        try:
            verified = IDJagAccessTokenAuthentication.verify_access_token(token_value)
        except AuthenticationFailed:
            return JsonResponse({"active": False}, status=200)
        is_self = self._is_self_introspection(request)
        if not is_self:
            caller_token = getattr(request, "oauth_caller_access_token", None)
            caller_client_id = credential_client_id or getattr(
                getattr(caller_token, "application", None), "client_id", None
            )
            if caller_client_id != verified.client_id:
                return JsonResponse({"active": False}, status=200)
        return _active_access_token_response(
            scope=" ".join(verified.scopes),
            expires_at=verified.expires_at,
            is_impersonated=False,
            scoped_teams=[],
            scoped_organizations=[verified.organization_id],
            application=OAuthApplication.objects.filter(client_id=verified.client_id).first(),
            self_introspecting_user=verified.user if is_self else None,
        )

    def _workload_token_response(self, request: HttpRequest, token_value: str) -> JsonResponse:
        """A workload access token has no client, so only the token itself can read it. The MCP server
        self-introspects to learn its scopes and the one project the token works in."""
        if not self._is_self_introspection(request):
            return JsonResponse({"active": False}, status=200)
        try:
            verified = WorkloadAccessTokenAuthentication.verify_access_token(token_value)
        except AuthenticationFailed:
            return JsonResponse({"active": False}, status=200)
        return _active_access_token_response(
            scope=" ".join(verified.scopes),
            expires_at=verified.expires_at,
            is_impersonated=False,
            scoped_teams=[verified.team_id],
            scoped_organizations=[verified.organization_id],
            application=None,
            self_introspecting_user=verified.user,
            current_context=(verified.organization_id, verified.team_id),
        )

    def get_token_response(self, request, token_value=None):
        """
        RFC 7662 Token Introspection response.

        Per Section 2.2, inactive/unknown tokens MUST return {"active": false} with no
        additional information. Active tokens include the required "active" field plus
        optional fields (token_type, scope, client_id, exp) as applicable.

        We search across all supported token types (access then refresh) per Section 2.1:
        "If the server is unable to locate the token using the given hint, it MUST extend
        its search across all of its supported token types."
        """
        if not token_value:
            return JsonResponse({"active": False}, status=200)

        credential_client_id = self._client_credentials_client_id(request)

        # The bearer path identifies its caller through `oauth_caller_access_token` below and
        # never reaches here. On the client-credentials path, treating an unidentifiable caller
        # as exempt from the ownership check below would be indistinguishable from disclosing
        # any token to anyone.
        is_client_credentials = not hasattr(request, "resource_owner")
        if is_client_credentials and credential_client_id is None:
            return JsonResponse({"active": False}, status=200)

        if IDJagAccessTokenAuthentication.is_id_jag_token(token_value):
            return self._id_jag_token_response(request, token_value, credential_client_id)
        if WorkloadAccessTokenAuthentication.is_workload_token(token_value):
            return self._workload_token_response(request, token_value)

        # The bearer caller is identified by the application its own token belongs to. The
        # `introspection` scope says a caller may introspect, not whose tokens it may read,
        # and `/oauth/register/` hands the scope to anyone, so the scope alone would let one
        # client read back every other client's tokens.
        caller_token = None
        if not is_client_credentials:
            caller_token = getattr(request, "oauth_caller_access_token", None)
            if caller_token is None:
                return JsonResponse({"active": False}, status=200)

        # Try access token first (indexed lookup via token_checksum)
        token_checksum = hashlib.sha256(token_value.encode("utf-8")).hexdigest()
        try:
            access_token = OAuthAccessToken.objects.get(token_checksum=token_checksum)
        except OAuthAccessToken.DoesNotExist:
            access_token = None

        if access_token:
            # A client-credentials caller may only introspect its own tokens. Being
            # confidential is not a meaningful barrier on its own, since /oauth/register/
            # issues a confidential client_id and secret to anyone who asks.
            if credential_client_id and getattr(access_token.application, "client_id", None) != credential_client_id:
                return JsonResponse({"active": False}, status=200)
            # `application_id` is nullable, so the primary-key match is what keeps the
            # self-introspection carve-out in verify_request working for a token that
            # carries no application.
            if caller_token is not None and not (
                access_token.pk == caller_token.pk
                or (
                    caller_token.application_id is not None
                    and access_token.application_id == caller_token.application_id
                )
            ):
                return JsonResponse({"active": False}, status=200)
            # RFC 7662 Section 2.2: expired tokens MUST return {"active": false}
            if not access_token.is_valid():
                return JsonResponse({"active": False}, status=200)
            # Deactivating a user drops their login sessions but leaves their OAuth tokens
            # intact, and callers that authorize on this response rather than merely describe a
            # token (the Streamlit proxy is one) would keep letting them in until it expires.
            # `user` is null for a client-credentials grant, which has no resource owner.
            if access_token.user is not None and not access_token.user.is_active:
                return JsonResponse({"active": False}, status=200)
            return _active_access_token_response(
                scope=access_token.scope,
                expires_at=int(calendar.timegm(access_token.expires.timetuple())),
                is_impersonated=access_token.impersonated_by_id is not None,
                scoped_teams=access_token.scoped_teams or [],
                scoped_organizations=access_token.scoped_organizations or [],
                application=access_token.application,
                sandbox_task_id=access_token.sandbox_task_id,
                supports_step_up=access_token.supports_step_up,
                self_introspecting_user=(
                    access_token.user if caller_token is not None and access_token.pk == caller_token.pk else None
                ),
            )

        # Fall back to refresh token (lookup by plaintext token — OAuthRefreshToken has
        # no token_checksum field; revoked tokens filtered via revoked__isnull=True)
        try:
            refresh_token = OAuthRefreshToken.objects.get(token=token_value, revoked__isnull=True)
        except OAuthRefreshToken.DoesNotExist:
            refresh_token = None

        if refresh_token:
            if credential_client_id and getattr(refresh_token.application, "client_id", None) != credential_client_id:
                return JsonResponse({"active": False}, status=200)
            # A refresh token is never the caller: it cannot be presented as a Bearer
            # credential, so it has no self-introspection case to preserve.
            if caller_token is not None and (
                caller_token.application_id is None or refresh_token.application_id != caller_token.application_id
            ):
                return JsonResponse({"active": False}, status=200)
            if not refresh_token.user.is_active:
                return JsonResponse({"active": False}, status=200)
            # Refresh tokens lack scope and exp fields on AbstractRefreshToken,
            # so we only return the fields that are available
            data = {
                "active": True,
                "token_type": "refresh_token",
                "scoped_teams": refresh_token.scoped_teams or [],
                "scoped_organizations": refresh_token.scoped_organizations or [],
            }
            if refresh_token.application:
                data["client_id"] = refresh_token.application.client_id
                data["client_name"] = refresh_token.application.name
            return JsonResponse(data)

        return JsonResponse({"active": False}, status=200)

    def get(self, request, *args, **kwargs):
        """
        Get the token from the URL parameters.
        URL: https://example.com/introspect?token=mF_9.B5f-4.1JqM
        """
        return self.get_token_response(request, request.GET.get("token", None))

    def post(self, request, *args, **kwargs):
        """
        Get the token from the body (supports both form-urlencoded and JSON).
        Form: token=mF_9.B5f-4.1JqM
        JSON: {"token": "mF_9.B5f-4.1JqM"}
        """
        token = request.POST.get("token")
        if not token and request.content_type == "application/json" and request.body:
            try:
                json_data = json.loads(request.body)
                token = json_data.get("token")
            except (json.JSONDecodeError, ValueError, RecursionError):
                pass
        return self.get_token_response(request, token)


class OAuthJwksInfoView(JwksInfoView):
    pass


class OAuthUserInfoView(UserInfoView):
    def _create_userinfo_response(self, request: HttpRequest) -> HttpResponse:
        valid, oauth_request = self.get_oauthlib_core().verify_request(request, scopes=["openid"])
        if valid:
            authenticator = OAuthAccessTokenAuthentication()
            authenticator.access_token = oauth_request.access_token
            try:
                enforce_ip_restrictions(request, oauth_request.user, authenticator)
            except PermissionDenied as error:
                return JsonResponse(
                    {
                        "error": "access_denied",
                        "error_description": str(error.detail),
                        "code": "ip_not_allowed",
                    },
                    status=status.HTTP_403_FORBIDDEN,
                )
        return cast(HttpResponse, super()._create_userinfo_response(request))


class _PublicMetadataView(APIView):
    """Shared base for the unauthenticated OAuth discovery documents.

    Pins the base URL to SITE_URL rather than the request Host header so a spoofed
    Host on a permissive-ALLOWED_HOSTS instance cannot steer these discovery
    documents to an attacker-controlled origin.
    """

    permission_classes: list = []
    authentication_classes: list = []

    def base_url(self) -> str:
        return absolute_uri().rstrip("/")

    def document(self, metadata: Document) -> JsonResponse:
        response = JsonResponse(metadata)
        response["Access-Control-Allow-Origin"] = "*"
        return response


class OAuthConnectDiscoveryInfoView(_PublicMetadataView):
    """
    OpenID Provider Metadata (OpenID Connect Discovery 1.0).
    """

    def get(self, request, *args, **kwargs):
        if not oauth2_settings.OIDC_ENABLED:
            raise NotFound()

        return self.document(openid_provider_metadata(self.base_url()))


class OAuthAuthorizationServerMetadataView(_PublicMetadataView):
    """
    OAuth 2.0 Authorization Server Metadata (RFC 8414).

    This endpoint enables MCP clients to discover PostHog's OAuth endpoints,
    including the DCR registration endpoint for dynamic client registration.

    Unlike OIDC Discovery (/.well-known/openid-configuration), this endpoint
    is specifically for OAuth-only clients that need DCR support.
    """

    def get(self, request, *args, **kwargs):
        return self.document(authorization_server_metadata(self.base_url(), get_region_info()))


class OAuthProtectedResourceMetadataView(_PublicMetadataView):
    """OAuth 2.0 Protected Resource Metadata (RFC 9728)."""

    def get(self, request, *args, **kwargs):
        return self.document(protected_resource_metadata(self.base_url()))
