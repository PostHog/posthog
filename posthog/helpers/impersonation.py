from datetime import timedelta
from typing import TYPE_CHECKING, Optional

from django.contrib import messages
from django.contrib.auth import BACKEND_SESSION_KEY, SESSION_KEY, get_user_model, load_backend
from django.core.signing import TimestampSigner
from django.http import HttpRequest

import structlog
import posthoganalytics
from loginas import settings as la_settings
from loginas.utils import is_impersonated_session, restore_original_login

if TYPE_CHECKING:
    from posthog.models.user import User

logger = structlog.get_logger(__name__)

IMPERSONATION_BLOCKED_METRIC = "auth.impersonation.blocked"


def record_impersonation_block(target: str) -> None:
    client = posthoganalytics.default_client
    if client is None:
        return
    try:
        client.metrics.count(IMPERSONATION_BLOCKED_METRIC, 1, attributes={"target": target})
    except Exception:
        logger.warning("impersonation_block_metric_failed", exc_info=True)


def is_impersonated(request: Optional[HttpRequest]) -> bool:
    """Whether the current action is being performed under staff impersonation.
    Use this instead of `is_impersonated_session` which misses MCP impersonation.

    `request` is optional — serializers used outside a view and programmatic deletions
    have no request, and a request-less action can't be impersonated, so that's `False`.

    Impersonation reaches the backend two ways:
    1. A loginas browser session - the staff user is impersonating through django admin,
       `is_impersonated_session` reads the session cookie.
    2. An OAuth access token minted during such a session (MCP). These API requests
       carry no session cookie, but the token records `impersonated_by`.
    """
    if request is None:
        return False
    if is_impersonated_session(request):
        return True

    # Call-time import: this helper is wired at django.setup() via the activity-log signal
    # handlers, and posthog.auth pulls zxcvbn/webauthn, which no background process needs.
    from posthog.auth import OAuthAccessTokenAuthentication  # noqa: PLC0415 — keeps the heavy dep off the import path

    authenticator = getattr(request, "successful_authenticator", None)
    if isinstance(authenticator, OAuthAccessTokenAuthentication):
        return authenticator.access_token.impersonated_by_id is not None
    return False


def end_impersonation(request: HttpRequest) -> None:
    """Log the staff user back in as themselves and drop messages queued during the impersonation."""
    # loginas queues "Your login is now switched to ..." when impersonation starts. Its redirect goes
    # to the frontend app, which never renders Django messages, so the message stays queued until the
    # next admin page. Without this, that page shows the stale message next to "logged back in".
    for _ in messages.get_messages(request):
        pass
    restore_original_login(request)


def get_original_user_id_from_session(request) -> int | None:
    """The original staff user's id in an impersonated session, read from the signed session value
    alone, so that callers on every request make no query."""
    try:
        original_session = request.session.get(la_settings.USER_SESSION_FLAG)
        if original_session is None:
            return None
        signer = TimestampSigner()
        original_user_pk = signer.unsign(
            original_session, max_age=timedelta(days=la_settings.USER_SESSION_DAYS_TIMESTAMP)
        )
        return int(original_user_pk)
    except Exception:
        return None


def get_original_user_from_session(request):
    """Extract the original staff user from an impersonated session."""
    original_user_pk = get_original_user_id_from_session(request)
    if original_user_pk is None:
        return None
    try:
        User = get_user_model()
        return User.objects.get(pk=original_user_pk)
    except Exception:
        return None


def get_impersonated_user(request):
    """Return the user being impersonated, looked up directly from the session.

    Reads `SESSION_KEY`/`BACKEND_SESSION_KEY` from the session (not `request.user`
    nor `request._cached_user`) so callers get the impersonated customer even after
    `AdminImpersonationMiddleware` has swapped both attributes to the original staff
    user on `/admin/` paths.
    """
    if not is_impersonated_session(request):
        return None
    try:
        user_id = request.session[SESSION_KEY]
        backend_path = request.session[BACKEND_SESSION_KEY]
    except KeyError:
        return None
    try:
        backend = load_backend(backend_path)
        return backend.get_user(user_id)
    except Exception:
        return None


def impersonation_context(request):
    """Template context processor exposing the impersonated user for admin templates.

    Only active for `/admin/` paths to avoid the per-render DB lookup
    `auth_get_user` performs on every other view.
    """
    if not getattr(request, "path", "").startswith("/admin/"):
        return {}
    return {"impersonated_user": get_impersonated_user(request)}


class Impersonation:
    @staticmethod
    def refusal(user: "User") -> str | None:
        """Why nobody can log in as this user. Staff log in as any other user. CAN_LOGIN_AS refuses the same cases on post."""
        if user.is_staff:
            return "This user is staff. Nobody can log in as a staff account"
        if user.is_service_account:
            return "Service accounts cannot use browser sessions"
        if user.allow_impersonation is False:
            return "This user turned off log in as user"
        return None
