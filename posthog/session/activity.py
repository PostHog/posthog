import uuid
import hashlib
from typing import TYPE_CHECKING, Optional, cast

from django.contrib.auth import BACKEND_SESSION_KEY, SESSION_KEY
from django.core.cache import cache
from django.db import transaction
from django.db.models import F
from django.http import HttpRequest
from django.utils import timezone

from loginas.utils import is_impersonated_session

from posthog.constants import AUTH_BACKEND_KEYS
from posthog.geoip import get_geoip_properties
from posthog.ip_restrictions import get_restriction_client_ip
from posthog.models import User
from posthog.models.activity_logging.utils import ActivityCredential
from posthog.ph_client import self_hosted_capture_reaches_posthog
from posthog.session.keys import row_key_forms, stored_key_candidates
from posthog.session.models import Session
from posthog.utils import _is_valid_ip_address, get_ip_address, get_short_user_agent

if TYPE_CHECKING:
    from rest_framework.request import Request

# Fixed, arbitrary namespace for deriving a session's public id. We expose `uuid5(namespace, key)`
# rather than the session key itself so the key — which can revoke a session — is never leaked, while
# the public id stays stable and opaque (the high-entropy key can't be recovered from it).
SESSION_PUBLIC_ID_NAMESPACE = uuid.UUID("d9c8b7a6-5432-4f10-9e8d-7c6b5a4f3e2d")

# Refresh display metadata at most once per window. Throttled via cache (never via the session) so
# the write can't mark the session modified and trigger a save that resets these columns.
METADATA_SYNC_INTERVAL_SECONDS = 5 * 60
_METADATA_SYNC_CACHE_PREFIX = "auth_session_synced:"


def session_public_id(stored_key: str) -> uuid.UUID:
    """The public id of the session whose row has `stored_key` in its `session_key` column."""
    return uuid.uuid5(SESSION_PUBLIC_ID_NAMESPACE, stored_key)


def session_stored_key(session: object) -> str | None:
    """The `session_key` column value of a request's session. Another session engine has no such
    value, so its key stands in."""
    stored_key = getattr(session, "stored_key", None)
    if isinstance(stored_key, str):
        return stored_key
    return getattr(session, "session_key", None)


def session_activity_credential(request: HttpRequest, impersonated_by_id: int | None) -> ActivityCredential:
    """The session credential for an activity row. Its id is the public id that the login sessions
    API lists and revokes by, so an investigator can go from a row to the live session."""
    # A login that switches users flushes the session, and the new key exists only once the
    # response saves it. The row then names the session without an id, rather than the old one.
    stored_key = session_stored_key(getattr(request, "session", None))
    return ActivityCredential(
        type="session",
        id=str(session_public_id(stored_key)) if stored_key else None,
        impersonated_by_id=impersonated_by_id,
    )


def client_attribution_properties(request: "HttpRequest | Request", user: User) -> dict[str, str]:
    """`$ip` and `session_public_id` for an event captured server-side about `user`, so an investigator
    can tell where the request came from and find the login session to revoke it.

    Without an explicit `$ip`, server-side capture records this server's egress address. An MCP call uses
    the end-user IP that the MCP server signed. The session id is left out when a token authenticated the
    request, or when the session is not logged in as `user` yet, because login() then replaces its key.
    A self-hosted install gets nothing, because its capture reaches PostHog's own project.
    """
    if self_hosted_capture_reaches_posthog():
        return {}
    from posthog.auth import SessionAuthentication  # noqa: PLC0415 — keeps posthog.auth off the model import path

    authenticator = getattr(request, "successful_authenticator", None)
    token_authenticated = authenticator is not None and not isinstance(authenticator, SessionAuthentication)
    request = getattr(request, "_request", request)
    properties: dict[str, str] = {}
    if ip := get_restriction_client_ip(request):
        properties["$ip"] = ip
    session = getattr(request, "session", None)
    if token_authenticated or session is None or session.get(SESSION_KEY) != str(user.pk):
        return properties
    if session.session_key is None:
        # login() over another account's session flushes it, and the new session has a key only once saved.
        session.save()
    properties["session_public_id"] = str(session_public_id(cast(str, session_stored_key(session))))
    return properties


def _location_from_ip(ip: Optional[str]) -> Optional[str]:
    properties = get_geoip_properties(ip)
    parts = [properties.get("$geoip_city_name"), properties.get("$geoip_country_name")]
    return ", ".join(part for part in parts if part) or None


def _login_method(request: HttpRequest) -> Optional[str]:
    backend = request.session.get(BACKEND_SESSION_KEY)
    method = AUTH_BACKEND_KEYS.get(backend) if backend else None
    return method if isinstance(method, str) else None


def list_user_sessions(user: User) -> list[Session]:
    """The user's live login sessions, most-recently-active first.

    The row IS the session, so filtering live rows by user is the whole query — there are no stale
    or ghost rows to reconcile. Sessions never refreshed since the swap (NULL last_activity) sort last.
    """
    return list(
        Session.objects.filter(user_id=user.pk, expire_date__gt=timezone.now()).order_by(
            F("last_activity").desc(nulls_last=True)
        )
    )


def sync_current_session_metadata(request: HttpRequest, force: bool = False) -> None:
    """Refresh display metadata (ip, UA, location, last_activity) on the current session row.

    Runs in the activity middleware on every authenticated request. Impersonation sessions are
    skipped — their row carries no `user_id` and must never surface in the impersonated user's list.
    """
    user = request.user
    if not isinstance(user, User) or not user.is_authenticated or user.pk is None:
        return
    if BACKEND_SESSION_KEY not in request.session:
        return
    session_key = request.session.session_key
    if not session_key:
        return
    if is_impersonated_session(request):
        return

    # Key the throttle by a hash of the session key, never the raw key (avoids storing it in cache keys).
    cache_key = f"{_METADATA_SYNC_CACHE_PREFIX}{hashlib.sha256(session_key.encode()).hexdigest()}"
    if not force and cache.get(cache_key):
        return

    ip = get_ip_address(request)
    fields = {
        "last_activity": timezone.now(),
        "ip": ip if _is_valid_ip_address(ip) else None,
        "short_user_agent": get_short_user_agent(request) or None,
        "location": _location_from_ip(ip),
        "login_method": _login_method(request),
    }
    # Note: the risk baseline columns (latitude/longitude/country_code/ua_signature/baseline_at) are
    # NOT written here. They are owned by evaluate_session_risk, which advances them only on low-risk
    # requests so a suspicious request can't overwrite the known-good reference (posthog/session/risk.py).

    # Defer the write to commit. This metadata is best-effort display data, so the write must never
    # add a query to the caller's transaction (which would break assertNumQueries assertions across
    # the suite) nor run against a transaction already broken by a handled IntegrityError. In
    # autocommit (no open transaction) on_commit runs immediately; mark the throttle only once the
    # write actually commits, so a rollback lets the next request retry.
    def _write() -> None:
        Session.objects.for_cookie_key(session_key).update(**fields)
        cache.set(cache_key, True, timeout=METADATA_SYNC_INTERVAL_SECONDS)

    transaction.on_commit(_write)


def revoke_other_sessions(user: User, keep_session_key: Optional[str]) -> int:
    """Revoke every login session for `user` except `keep_session_key`. Returns the count revoked."""
    queryset = Session.objects.filter(user_id=user.pk)
    if keep_session_key:
        queryset = queryset.exclude(session_key__in=stored_key_candidates(keep_session_key))
    count, _ = queryset.delete()
    return count


def revoke_other_sessions_for_request(request: HttpRequest, user: User) -> int:
    """Revoke the user's other login sessions on a credential change, keeping the request's own
    session. No-op while impersonating so staff support never mass-logs-out a customer. Returns the
    count revoked."""
    if is_impersonated_session(request):
        return 0
    return revoke_other_sessions(user, request.session.session_key)


def revoke_user_auth_session(user: User, public_id: str) -> bool:
    """Revoke a single login session owned by `user`, identified by its public id. Self-only.

    Returns False if the id is malformed or doesn't match one of the user's sessions.
    """
    try:
        target = uuid.UUID(str(public_id))
    except (ValueError, AttributeError, TypeError):
        return False
    # The public id is a one-way derivation of the key, so match by recomputing over the user's own
    # (small) set of sessions rather than querying it directly.
    for session_key in Session.objects.filter(user_id=user.pk).values_list("session_key", flat=True):
        if session_public_id(session_key) == target:
            deleted, _ = Session.objects.filter(user_id=user.pk, session_key__in=row_key_forms(session_key)).delete()
            return deleted > 0
    return False
