"""Several signed-in accounts in one browser.

The session cookie holds the active account. Up to `MAX_SIGNED_IN_ACCOUNTS - 1` more accounts are
parked: their session rows stay in the database unchanged, and an HttpOnly cookie lists their session
keys. A switch makes a parked session the active one without a new login, so it keeps the session's
creation time, re-auth window and risk flags exactly as they were.

The list cookie is not signed. A session key authenticates itself, so a person who edits the cookie
can only add keys they already hold.
"""

import re
import time
from collections.abc import Mapping, Sequence
from dataclasses import field
from enum import StrEnum
from typing import Any

from django.conf import settings
from django.contrib.auth import BACKEND_SESSION_KEY, HASH_SESSION_KEY, SESSION_KEY
from django.contrib.auth.models import AnonymousUser
from django.http import HttpRequest, HttpResponseBase
from django.middleware.csrf import rotate_token
from django.utils import timezone
from django.utils.crypto import constant_time_compare

from loginas.settings import USER_SESSION_FLAG

from posthog.dataclasses import frozen
from posthog.middleware import session_age_for_user
from posthog.models import User
from posthog.session.activity import session_public_id
from posthog.session.backend import SessionStore
from posthog.session.models import Session

MAX_SIGNED_IN_ACCOUNTS = 3

_SESSION_KEY_PATTERN = re.compile(r"^[a-z0-9]{32}$")
_COOKIE_SEPARATOR = "."


class ParkedSessionProblem(StrEnum):
    NOT_SIGNED_IN = "not_signed_in"
    IMPERSONATION = "impersonation"
    UNKNOWN_BACKEND = "unknown_backend"
    USER_UNAVAILABLE = "user_unavailable"
    PASSWORD_CHANGED = "password_changed"
    EXPIRED = "expired"


@frozen
class ParkedAccount:
    session_key: str = field(repr=False)
    user: User

    @property
    def public_id(self) -> str:
        return str(session_public_id(self.session_key))


@frozen
class ParkedAccounts:
    usable: list[ParkedAccount]
    unusable_keys: list[str] = field(repr=False)

    @property
    def usable_keys(self) -> list[str]:
        return [account.session_key for account in self.usable]


def accounts_cookie_name() -> str:
    # The `__Host-` prefix stops another posthog.com subdomain from setting or shadowing the cookie.
    # Browsers accept the prefix only on a Secure cookie, so a plain-HTTP install uses the bare name.
    return "__Host-posthog_accounts" if settings.SESSION_COOKIE_SECURE else "posthog_accounts"


def read_parked_session_keys(request: HttpRequest) -> list[str]:
    raw_value = request.COOKIES.get(accounts_cookie_name(), "")
    active_key = request.session.session_key

    keys: list[str] = []
    for key in raw_value.split(_COOKIE_SEPARATOR):
        if _SESSION_KEY_PATTERN.match(key) and key != active_key and key not in keys:
            keys.append(key)

    # The cookie is client-controlled, so the cap holds here and not only where the server writes it.
    return keys[: MAX_SIGNED_IN_ACCOUNTS - 1]


def write_parked_session_keys(response: HttpResponseBase, keys: Sequence[str]) -> None:
    if not keys:
        response.delete_cookie(accounts_cookie_name(), path="/", samesite="Lax")
        return

    response.set_cookie(
        accounts_cookie_name(),
        _COOKIE_SEPARATOR.join(keys),
        max_age=settings.SESSION_COOKIE_AGE,
        path="/",
        secure=settings.SESSION_COOKIE_SECURE,
        httponly=True,
        samesite="Lax",
    )


def parked_session_problem(
    *,
    data: Mapping[str, Any],
    user: User | None,
    session_age_seconds: int,
    now: float,
) -> ParkedSessionProblem | None:
    """Why a parked session cannot become the active one, or None when it can.

    It repeats the checks that the next request after a switch runs anyway, so that the account list
    never offers a session that would end on its first use.
    """
    if SESSION_KEY not in data:
        return ParkedSessionProblem.NOT_SIGNED_IN

    if USER_SESSION_FLAG in data:
        return ParkedSessionProblem.IMPERSONATION

    if data.get(BACKEND_SESSION_KEY) not in settings.AUTHENTICATION_BACKENDS:
        return ParkedSessionProblem.UNKNOWN_BACKEND

    if user is None or not user.is_active or not user.is_human:
        return ParkedSessionProblem.USER_UNAVAILABLE

    if not _session_hash_matches(data.get(HASH_SESSION_KEY), user):
        return ParkedSessionProblem.PASSWORD_CHANGED

    created_at = data.get(settings.SESSION_COOKIE_CREATED_AT_KEY)
    if not isinstance(created_at, int | float) or now - created_at > session_age_seconds:
        return ParkedSessionProblem.EXPIRED

    return None


def _session_hash_matches(session_hash: object, user: User) -> bool:
    # The same comparison that `django.contrib.auth.get_user` makes, which ends the session on a
    # mismatch. A password change in another browser changes the hash.
    if not isinstance(session_hash, str) or not session_hash:
        return False

    if constant_time_compare(session_hash, user.get_session_auth_hash()):
        return True

    return any(
        constant_time_compare(session_hash, fallback_hash) for fallback_hash in user.get_session_auth_fallback_hash()
    )


def load_parked_accounts(keys: Sequence[str], *, active_user: User | None) -> ParkedAccounts:
    rows = Session.objects.filter(session_key__in=keys, expire_date__gt=timezone.now())
    decoder = SessionStore()
    data_by_key = {row.session_key: decoder.decode(row.session_data) for row in rows}
    users_by_id = User.objects.in_bulk(
        [user_id for data in data_by_key.values() if (user_id := _session_user_id(data)) is not None]
    )

    now = time.time()
    seen_user_ids = {active_user.pk} if active_user is not None else set()
    usable: list[ParkedAccount] = []
    unusable_keys: list[str] = []

    for key in keys:
        data = data_by_key.get(key)
        user_id = _session_user_id(data) if data is not None else None
        user = users_by_id.get(user_id) if user_id is not None else None

        if data is None or user_id in seen_user_ids:
            unusable_keys.append(key)
            continue

        problem = parked_session_problem(
            data=data,
            user=user,
            session_age_seconds=session_age_for_user(user) if user is not None else settings.SESSION_COOKIE_AGE,
            now=now,
        )
        if problem is not None or user is None:
            unusable_keys.append(key)
            continue

        seen_user_ids.add(user.pk)
        usable.append(ParkedAccount(session_key=key, user=user))

    return ParkedAccounts(usable=usable, unusable_keys=unusable_keys)


def _session_user_id(data: Mapping[str, Any]) -> int | None:
    try:
        return int(data[SESSION_KEY])
    except (KeyError, TypeError, ValueError):
        return None


def end_sessions(keys: Sequence[str]) -> None:
    if keys:
        Session.objects.filter(session_key__in=keys).delete()


def park_active_session(request: HttpRequest, parked: ParkedAccounts) -> list[str]:
    """Set the active session aside and give the request an empty one, so the next login starts fresh.

    Django's `logout()` and `flush()` would delete the session row, so neither is used here. Returns
    the keys for the list cookie, the parked session first.
    """
    active_session = request.session
    active_session.save()

    request.session = SessionStore()
    request.user = AnonymousUser()

    return [str(active_session.session_key), *parked.usable_keys]


def activate_parked_session(request: HttpRequest, account: ParkedAccount, parked: ParkedAccounts) -> list[str]:
    """Make `account` the active session. Returns the keys for the list cookie.

    This does not call `login()`: its `user_logged_in` receivers restamp the session creation time and
    the re-auth time, which would extend the session and open the sensitive-action window.
    """
    remaining_keys = [key for key in parked.usable_keys if key != account.session_key]

    active_session = request.session
    if request.user.is_authenticated:
        active_session.save()
        remaining_keys = [str(active_session.session_key), *remaining_keys]
    elif active_session.session_key is not None:
        # An anonymous session holds only an unfinished login, which nothing can resume after the switch.
        active_session.delete()

    activated_session = SessionStore(account.session_key)
    # A loaded store saves only when modified. Saving it makes SessionMiddleware send the new session
    # cookie, and it extends the row's expiry the way any active session's is extended.
    activated_session.modified = True
    request.session = activated_session
    request.user = account.user

    # A page from before the switch must not reuse its CSRF token for the new account.
    rotate_token(request)

    return remaining_keys[: MAX_SIGNED_IN_ACCOUNTS - 1]
