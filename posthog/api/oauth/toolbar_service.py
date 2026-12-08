"""
Toolbar OAuth backend primitives.

Non-obvious behavior documented here:
- We keep one OAuth app per organization (not global, not per team).
- The redirect URI is derived from settings.SITE_URL (one per deployment).
- OAuth state is both signed and one-time-use (cache-backed) to prevent replay.
- The app's scope ceiling is the toolbar's own scope list, so a request for more
  scopes than the toolbar asks for (including `*`) resolves to that list.
"""

import re
import hmac
import hashlib
import secrets
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlencode, urlparse, urlunparse

from django.conf import settings
from django.core import signing
from django.db import transaction

import requests
import structlog

from posthog.api.utils import canonicalize_encoded_url, strip_url_userinfo, unparsed_hostname_in_allowed_url_list
from posthog.caching.plain_data_cache import plain_data_cache as cache
from posthog.models import Team, User
from posthog.models.oauth import (
    OIDC_SIGNING_KEY_MISSING_MESSAGE,
    OAuthAccessToken,
    OAuthApplication,
    OAuthGrant,
    is_loopback_host,
    oauth_scope_tokens_expression,
    oidc_signing_key_configured,
    revoke_application_sessions,
)
from posthog.models.organization import Organization
from posthog.scopes.oauth import ALWAYS_ALLOWED_SCOPES

logger = structlog.get_logger(__name__)

STATE_SIGNER_SALT = "toolbar-oauth-state-v1"
STATE_VERSION = 1
CALLBACK_PATH = "/toolbar_oauth/callback"
WILDCARD_SCOPE = "*"


def _get_redirect_uri() -> str:
    return f"{settings.SITE_URL}{CALLBACK_PATH}"


def _get_scope_ceiling() -> list[str]:
    return [scope for scope in settings.TOOLBAR_OAUTH_SCOPES if scope not in ALWAYS_ALLOWED_SCOPES]


def _toolbar_application_fields() -> dict[str, str | bool]:
    # The name alone does not identify the toolbar app, because another client can take the same name.
    # Only staff can mark an app first-party, and every toolbar app is created first-party.
    return {
        "name": settings.TOOLBAR_OAUTH_APPLICATION_NAME,
        "client_type": OAuthApplication.CLIENT_PUBLIC,
        "authorization_grant_type": OAuthApplication.GRANT_AUTHORIZATION_CODE,
        "is_first_party": True,
    }


def _is_toolbar_application(application: OAuthApplication) -> bool:
    if application.organization_id is None:
        return False

    return all(getattr(application, field) == value for field, value in _toolbar_application_fields().items())


def _sync_scope_ceiling(application: OAuthApplication) -> bool:
    """Returns whether the sync revoked every session of the app."""
    scope_ceiling = _get_scope_ceiling()
    if application.scopes != scope_ceiling or application.optional_scopes:
        application.scopes = scope_ceiling
        application.optional_scopes = []
        application.save(update_fields=["scopes", "optional_scopes"])
        logger.info("toolbar_oauth_scope_ceiling_updated", organization_id=application.organization_id)

    # A refresh keeps a `*` token as `*` even under an explicit ceiling, and a code
    # exchange mints the scopes its grant already holds, so the ceiling alone does not
    # end either. The toolbar never asks for `*`, so these come only from a request
    # made outside the toolbar flow. Revoking every session and grant of the app makes
    # the toolbar sign in again under the ceiling. The check runs on every launch, not
    # only when the ceiling changes, because an authorize request that read the app
    # before the ceiling was saved can still store a `*` grant after it.
    if not _has_wildcard_tokens_or_grants(application):
        return False

    revoke_application_sessions(application)
    logger.info("toolbar_oauth_wildcard_sessions_revoked", organization_id=application.organization_id)
    return True


def _has_wildcard_tokens_or_grants(application: OAuthApplication) -> bool:
    if OAuthAccessToken.with_scope(WILDCARD_SCOPE).filter(application=application).exists():
        return True

    return (
        OAuthGrant.objects.alias(scope_tokens=oauth_scope_tokens_expression())
        .filter(application=application, scope_tokens__contains=[WILDCARD_SCOPE])
        .exists()
    )


class ToolbarOAuthStateCache:
    """
    One-time-use state nonces for toolbar OAuth.
    Mark a nonce as pending when building the auth URL; claim it during token exchange.
    """

    def __init__(self) -> None:
        self._pending_prefix = "toolbar_oauth_state"
        self._used_prefix = "toolbar_oauth_state_used"

    @property
    def _timeout(self) -> int:
        return settings.TOOLBAR_OAUTH_STATE_TTL_SECONDS

    def _key(self, prefix: str, nonce: str) -> str:
        return f"{prefix}:{nonce}"

    def mark_pending(self, nonce: str) -> None:
        cache.set(self._key(self._pending_prefix, nonce), True, timeout=self._timeout)

    def claim_or_raise(self, nonce: str, code: str = "") -> None:
        """
        Claim the nonce for one-time use, recording a digest of the authorization code that claimed it.
        Raises ToolbarOAuthError if already used (replay) or not found/expired.
        Uses the same external error for all failure modes to avoid leaking
        whether a nonce exists or was already consumed.
        """
        used_key = self._key(self._used_prefix, nonce)
        pending_key = self._key(self._pending_prefix, nonce)
        if cache.get(used_key):
            raise ToolbarOAuthError("state_replay", "OAuth state nonce already used", 400)
        if not cache.get(pending_key):
            raise ToolbarOAuthError("state_not_found", "OAuth state nonce not found or expired", 400)
        # cache.add is atomic: only one concurrent request can claim this nonce
        if not cache.add(used_key, _code_digest(code), timeout=self._timeout):
            raise ToolbarOAuthError("state_replay", "OAuth state nonce already used", 400)
        cache.delete(pending_key)

    def was_claimed_with(self, nonce: str, code: str) -> bool:
        claimed_digest = cache.get(self._key(self._used_prefix, nonce))
        return isinstance(claimed_digest, str) and hmac.compare_digest(claimed_digest, _code_digest(code))


def _code_digest(code: str) -> str:
    return hashlib.sha256(code.encode()).hexdigest()


toolbar_oauth_state_cache = ToolbarOAuthStateCache()


class ToolbarOAuthError(Exception):
    def __init__(self, code: str, detail: str, status_code: int = 400) -> None:
        self.code = code
        self.detail = detail
        self.status_code = status_code
        super().__init__(detail)


class ToolbarOAuthStateReplayError(ToolbarOAuthError):
    """An earlier callback already claimed this state with the same code, so it may have handed the code over."""


@dataclass
class ToolbarOAuthState:
    nonce: str
    user_id: int
    team_id: int
    app_url: str
    action_id: int | None = None
    experiment_id: int | str | None = None
    product_tour_id: str | None = None
    user_intent: str | None = None


def normalize_and_validate_app_url(team: Team, app_url: str) -> str:
    # Everything below - the scheme checks, the allowlist check, and the returned redirect target -
    # has to see the same URL, so canonicalize before any of them run.
    app_url = canonicalize_encoded_url(app_url)
    try:
        parsed = urlparse(app_url)
    except ValueError as exc:
        raise ToolbarOAuthError("invalid_app_url", "Invalid app_url", 400) from exc

    if not parsed.scheme or not parsed.hostname:
        raise ToolbarOAuthError("invalid_app_url", "app_url must include scheme and host", 400)

    if parsed.scheme not in ["http", "https"]:
        raise ToolbarOAuthError("invalid_app_url", "app_url must use http or https", 400)

    if parsed.scheme == "http" and not is_loopback_host(parsed.hostname):
        raise ToolbarOAuthError("invalid_app_url", "app_url must use https for non-loopback hosts", 400)

    if not team or not unparsed_hostname_in_allowed_url_list(team.app_urls, app_url):
        raise ToolbarOAuthError(
            "forbidden_app_url",
            f"Can only redirect to a permitted domain. The hostname '{parsed.hostname}' is not in this project's authorized URLs.",
            403,
        )

    app_url = strip_url_userinfo(app_url)
    parsed = urlparse(app_url)

    # Strip __posthog and __posthog_toolbar hash params — posthog-js toolbar
    # launch params must not survive the OAuth round-trip or they cause a
    # re-initialization loop, and leftover __posthog_toolbar params cause
    # duplicate params on re-authentication.
    if parsed.fragment and "__posthog" in parsed.fragment:
        # `?` separator covers SPA hash routes (#/login?__posthog_toolbar=...);
        # `&` covers traditional fragment params (#section1&__posthog_toolbar=...).
        clean_fragment = re.sub(r"[?&]?__posthog_toolbar=[^&]*", "", parsed.fragment)
        clean_fragment = re.sub(r"[?&]?__posthog=[^&]*", "", clean_fragment).strip("?&")
        return urlunparse(parsed._replace(fragment=clean_fragment))

    return app_url


def _require_oidc_signing_key() -> None:
    if not oidc_signing_key_configured():
        raise ToolbarOAuthError("server_error", OIDC_SIGNING_KEY_MISSING_MESSAGE, 500)


def get_or_create_toolbar_oauth_application(user: User) -> OAuthApplication:
    """
    Return the toolbar OAuth app for the user's organization.

    The app is org-scoped so organizations do not share client IDs.
    The redirect URI is derived from settings.SITE_URL.
    """
    redirect_uri = _get_redirect_uri()
    app_name = settings.TOOLBAR_OAUTH_APPLICATION_NAME

    if user.organization is None:
        raise ToolbarOAuthError("no_organization", "User has no organization", 400)

    # Serialize first-time app creation per org to avoid duplicate rows under
    # concurrent requests (no unique DB constraint exists for this shape).
    with transaction.atomic():
        Organization.objects.select_for_update().get(pk=user.organization.pk)

        existing = OAuthApplication.objects.filter(
            organization=user.organization, **_toolbar_application_fields()
        ).first()

        if existing:
            if existing.redirect_uris != redirect_uri:
                _require_oidc_signing_key()
                existing.redirect_uris = redirect_uri
                existing.save(update_fields=["redirect_uris"])
                logger.info(
                    "toolbar_oauth_redirect_uri_updated",
                    organization_id=user.organization.pk,
                    redirect_uri=redirect_uri,
                )

            _sync_scope_ceiling(existing)
            return existing

        _require_oidc_signing_key()
        app = OAuthApplication.objects.create(
            name=app_name,
            user=user,
            organization=user.organization,
            client_type=OAuthApplication.CLIENT_PUBLIC,
            authorization_grant_type=OAuthApplication.GRANT_AUTHORIZATION_CODE,
            redirect_uris=redirect_uri,
            algorithm="RS256",
            is_first_party=True,
            scopes=_get_scope_ceiling(),
        )
        logger.info(
            "toolbar_oauth_application_created",
            organization_id=user.organization.pk,
            redirect_uri=redirect_uri,
        )
        return app


def sync_toolbar_scope_ceiling_on_refresh(application: OAuthApplication) -> bool:
    """Apply the toolbar scope ceiling to the app of a refresh token, if it is the toolbar app.

    A launch syncs the ceiling, but a toolbar that keeps a stored token only refreshes, and a
    refresh token also works at `/oauth/token/` without the toolbar. Without this sync, an app
    created before the ceiling existed keeps no ceiling, and its `*` tokens keep refreshing as `*`.

    Returns whether the sync revoked every session of the app, which includes the refresh token
    being presented.
    """
    if not _is_toolbar_application(application):
        return False

    with transaction.atomic():
        return _sync_scope_ceiling(application)


def build_toolbar_oauth_state(state: ToolbarOAuthState) -> tuple[str, datetime]:
    """
    Build a signed state envelope and mark its nonce as pending in cache.

    Signature protects integrity of the embedded context. The cache marker lets
    us enforce one-time-use later during exchange.
    """
    nonce = state.nonce
    now = datetime.now(UTC)
    expires_at = now.timestamp() + settings.TOOLBAR_OAUTH_STATE_TTL_SECONDS

    payload: dict[str, Any] = {
        "v": STATE_VERSION,
        "nonce": nonce,
        "user_id": state.user_id,
        "team_id": state.team_id,
        "app_url": state.app_url,
        "action_id": state.action_id,
        "experiment_id": state.experiment_id,
        "product_tour_id": state.product_tour_id,
        "user_intent": state.user_intent,
        "iat": int(now.timestamp()),
    }

    signed_state = signing.dumps(payload, salt=STATE_SIGNER_SALT)
    toolbar_oauth_state_cache.mark_pending(nonce)
    return signed_state, datetime.fromtimestamp(expires_at, tz=UTC)


def validate_and_consume_toolbar_oauth_state(
    signed_state: str,
    request_user: User,
    request_team: Team,
    code: str,
) -> dict[str, Any]:
    """
    Verify state integrity and consume nonce to prevent replay.

    This enforces:
    - signature/expiry checks
    - nonce existence and one-time use
    - state binding to current user/team/app_url
    """
    try:
        payload = signing.loads(signed_state, salt=STATE_SIGNER_SALT, max_age=settings.TOOLBAR_OAUTH_STATE_TTL_SECONDS)
    except signing.SignatureExpired as exc:
        logger.warning("toolbar_oauth_state_validation_failed", code="invalid_state", reason="expired")
        raise ToolbarOAuthError("invalid_state", "OAuth state has expired", 400) from exc
    except signing.BadSignature as exc:
        logger.warning("toolbar_oauth_state_validation_failed", code="invalid_state", reason="bad_signature")
        raise ToolbarOAuthError("invalid_state", "OAuth state is invalid", 400) from exc

    if payload.get("v") != STATE_VERSION:
        logger.warning("toolbar_oauth_state_validation_failed", code="invalid_state", reason="wrong_version")
        raise ToolbarOAuthError("invalid_state", "Invalid OAuth state version", 400)

    nonce = payload.get("nonce")
    if not nonce:
        logger.warning("toolbar_oauth_state_validation_failed", code="invalid_state", reason="missing_nonce")
        raise ToolbarOAuthError("invalid_state", "OAuth state is missing nonce", 400)

    # Check the binding before the nonce is claimed. A state of another user or team then cannot use up the
    # owner's nonce, and it never reaches the replay error, which tells the callback to keep the grant.
    if payload.get("user_id") != request_user.pk:
        logger.warning("toolbar_oauth_state_validation_failed", code="state_user_mismatch")
        raise ToolbarOAuthError("state_user_mismatch", "OAuth state user mismatch", 400)

    if payload.get("team_id") != request_team.pk:
        logger.warning("toolbar_oauth_state_validation_failed", code="state_team_mismatch")
        raise ToolbarOAuthError("state_team_mismatch", "OAuth state team mismatch", 400)

    try:
        toolbar_oauth_state_cache.claim_or_raise(nonce, code)
    except ToolbarOAuthError as exc:
        logger.warning("toolbar_oauth_state_validation_failed", code="invalid_state", reason=exc.code)
        replays_claimed_code = exc.code == "state_replay" and toolbar_oauth_state_cache.was_claimed_with(nonce, code)
        error_class = ToolbarOAuthStateReplayError if replays_claimed_code else ToolbarOAuthError
        raise error_class("invalid_state", "OAuth state is invalid", 400) from exc

    app_url = payload.get("app_url")
    if not app_url:
        raise ToolbarOAuthError("invalid_state", "OAuth state is missing app_url", 400)
    normalize_and_validate_app_url(request_team, app_url)
    return payload


def build_authorization_url(
    application: OAuthApplication,
    state: str,
    code_challenge: str,
) -> str:
    redirect_uri = _get_redirect_uri()
    scopes = " ".join(settings.TOOLBAR_OAUTH_SCOPES)

    params = {
        "client_id": application.client_id,
        "redirect_uri": redirect_uri,
        "response_type": "code",
        "state": state,
        "code_challenge": code_challenge,
        "code_challenge_method": "S256",
        "scope": scopes,
    }

    return f"{settings.SITE_URL}/oauth/authorize/?{urlencode(params)}"


def _post_to_token_endpoint(data: dict[str, str], error_code: str) -> dict[str, Any]:
    """POST to the OAuth token endpoint and return the parsed payload."""
    token_url = f"{settings.SITE_URL}/oauth/token/"

    try:
        response = requests.post(
            token_url,
            data=data,
            timeout=settings.TOOLBAR_OAUTH_EXCHANGE_TIMEOUT_SECONDS,
        )
    except requests.RequestException as exc:
        logger.warning("toolbar_oauth_token_request_failed", code=error_code, error=str(exc))
        raise ToolbarOAuthError(error_code, "Failed to reach token endpoint", 500) from exc

    if response.content:
        try:
            payload = response.json()
        except (ValueError, requests.exceptions.JSONDecodeError):
            logger.warning("toolbar_oauth_token_request_failed", code=error_code, status=502)
            raise ToolbarOAuthError(error_code, "Non-JSON response from token endpoint", 502)
    else:
        payload = {}

    if response.status_code >= 400:
        error = payload.get("error", error_code)
        detail = payload.get("error_description", "OAuth token request failed")
        # Remap 401/403 from the internal OAuth server to 400: these mean
        # "bad client parameters", not "caller needs to authenticate".
        raw_status = response.status_code
        if raw_status in (401, 403):
            error_status = 400
        elif 400 <= raw_status < 600:
            error_status = raw_status
        else:
            error_status = 502
        logger.warning("toolbar_oauth_token_request_failed", code=error, status=error_status, detail=detail)
        raise ToolbarOAuthError(error, detail, error_status)

    if not payload.get("access_token"):
        raise ToolbarOAuthError(error_code, "Token response missing access_token", 502)

    return {
        "access_token": payload["access_token"],
        "refresh_token": payload.get("refresh_token"),
        "expires_in": payload.get("expires_in"),
        "token_type": payload.get("token_type"),
        "scope": payload.get("scope"),
    }


def exchange_code_for_tokens(
    client_id: str,
    code: str,
    code_verifier: str,
) -> dict[str, Any]:
    """Exchange an authorization code for tokens by calling the token endpoint."""
    return _post_to_token_endpoint(
        data={
            "grant_type": "authorization_code",
            "client_id": client_id,
            "code": code,
            "redirect_uri": _get_redirect_uri(),
            "code_verifier": code_verifier,
        },
        error_code="token_exchange_failed",
    )


def refresh_tokens(
    client_id: str,
    refresh_token: str,
) -> dict[str, Any]:
    """Exchange a refresh token for new access + refresh tokens."""
    return _post_to_token_endpoint(
        data={
            "grant_type": "refresh_token",
            "client_id": client_id,
            "refresh_token": refresh_token,
        },
        error_code="token_refresh_failed",
    )


def new_state_nonce() -> str:
    return secrets.token_urlsafe(24)
