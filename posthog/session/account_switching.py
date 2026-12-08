"""Several signed-in accounts in one browser.

The session cookie holds the active account. Up to `MAX_SIGNED_IN_ACCOUNTS - 1` more accounts are
parked: their session rows stay in the database, and an account set lists their keys. A switch makes
a parked session the active one without a new login, so it keeps the session's creation time,
re-auth window and risk flags exactly as they were.

The account set is a row in the session table with no user. The browser's accounts cookie holds only
that row's key, so the cookie never carries a session key that signs in on its own.

The set is unlocked only for its own accounts: when the active account is one of them, or when the
signed-out session is the one that `add` started. After a logout, the browser still lists the parked
accounts, but a switch needs a sign-in to one of them first. A sign-in to an account outside the set
ends the parked sessions, because they belong to another person.
"""

import re
import time
from collections.abc import Mapping, Sequence
from dataclasses import field, replace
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


_ACCOUNT_SET_DATA_KEY = "posthog_account_set"
# Set in the signed-out session that `add` starts, so that session can switch back or sign in to join the set.
_ADDING_ACCOUNT_SESSION_KEY = "posthog_adding_account_to"


@frozen
class AccountSet:
    key: str | None = field(repr=False)
    session_keys: list[str] = field(repr=False)
    user_ids: list[int]


EMPTY_ACCOUNT_SET = AccountSet(key=None, session_keys=[], user_ids=[])


def read_account_set(request: HttpRequest) -> AccountSet:
    key = request.COOKIES.get(accounts_cookie_name(), "")
    if not _SESSION_KEY_PATTERN.match(key):
        return EMPTY_ACCOUNT_SET

    store = SessionStore(key)
    record = store.load().get(_ACCOUNT_SET_DATA_KEY)
    if store.session_key is None or not isinstance(record, dict):
        return EMPTY_ACCOUNT_SET

    active_key = request.session.session_key
    session_keys: list[str] = []
    for session_key in record.get("session_keys", []):
        if (
            isinstance(session_key, str)
            and _SESSION_KEY_PATTERN.match(session_key)
            and session_key != active_key
            and session_key not in session_keys
        ):
            session_keys.append(session_key)

    user_ids = [user_id for user_id in record.get("user_ids", []) if isinstance(user_id, int)]
    return AccountSet(key=key, session_keys=session_keys[: MAX_SIGNED_IN_ACCOUNTS - 1], user_ids=user_ids)


def store_account_set(account_set: AccountSet) -> AccountSet:
    """Write the set to its row, creating the row when needed. An empty set deletes the row."""
    if not account_set.session_keys:
        delete_account_set(account_set)
        return EMPTY_ACCOUNT_SET

    store = SessionStore(account_set.key)
    store[_ACCOUNT_SET_DATA_KEY] = {"session_keys": account_set.session_keys, "user_ids": account_set.user_ids}
    store.save()
    return replace(account_set, key=store.session_key)


def delete_account_set(account_set: AccountSet) -> None:
    if account_set.key is not None:
        SessionStore().delete(account_set.key)


def write_accounts_cookie(response: HttpResponseBase, account_set: AccountSet) -> None:
    if account_set.key is None or not account_set.session_keys:
        response.delete_cookie(accounts_cookie_name(), path="/", samesite="Lax")
        return

    response.set_cookie(
        accounts_cookie_name(),
        account_set.key,
        max_age=settings.SESSION_COOKIE_AGE,
        path="/",
        secure=settings.SESSION_COOKIE_SECURE,
        httponly=True,
        samesite="Lax",
    )


def account_set_unlocked(request: HttpRequest, account_set: AccountSet, active_user: User | None) -> bool:
    """Whether this request may switch into the set's parked accounts without signing in to them."""
    if account_set.key is None:
        return False

    if active_user is not None and active_user.pk in account_set.user_ids:
        return True

    # The signed-out session that `add` started holds the marker until an account signs in and joins the set.
    return request.session.get(_ADDING_ACCOUNT_SESSION_KEY) == account_set.key


def without_session(account_set: AccountSet, account: "ParkedAccount") -> AccountSet:
    return replace(
        account_set,
        session_keys=[key for key in account_set.session_keys if key != account.session_key],
        user_ids=[user_id for user_id in account_set.user_ids if user_id != account.user.pk],
    )


def bind_account_set_on_login(request: HttpRequest | None, user: User) -> None:
    """Join the browser's account set on a sign-in, or end it when someone outside it signs in."""
    if request is None or not hasattr(request, "session") or USER_SESSION_FLAG in request.session:
        return

    account_set = read_account_set(request)
    if account_set.key is None:
        return

    adding = request.session.pop(_ADDING_ACCOUNT_SESSION_KEY, None) == account_set.key
    if adding or user.pk in account_set.user_ids:
        if user.pk not in account_set.user_ids:
            store_account_set(replace(account_set, user_ids=[*account_set.user_ids, user.pk]))
        return

    end_sessions(account_set.session_keys)
    delete_account_set(account_set)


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


def _park(request: HttpRequest) -> str:
    # A new key for the parked session. A request from a page of this account that finishes after the
    # switch then cannot send the old key back in the session cookie and undo the switch: its save
    # finds no row and fails.
    active_session = request.session
    active_session.cycle_key()
    return str(active_session.session_key)


def park_active_session(
    request: HttpRequest, user: User, account_set: AccountSet, parked: ParkedAccounts
) -> AccountSet:
    """Set the active session aside and give the request an empty one, so the next login starts fresh.

    Django's `logout()` and `flush()` would delete the session row, so neither is used here. Returns
    the stored account set, the parked session first. The empty session remembers the set, so it can
    switch back, and the account that signs in next joins the set.
    """
    parked_key = _park(request)

    account_set = store_account_set(
        AccountSet(
            key=account_set.key,
            session_keys=[parked_key, *parked.usable_keys][: MAX_SIGNED_IN_ACCOUNTS - 1],
            user_ids=_with_user(account_set.user_ids, user.pk),
        )
    )

    request.session = SessionStore()
    request.session[_ADDING_ACCOUNT_SESSION_KEY] = account_set.key
    request.user = AnonymousUser()
    return account_set


def activate_parked_session(
    request: HttpRequest, account: ParkedAccount, account_set: AccountSet, parked: ParkedAccounts
) -> AccountSet:
    """Make `account` the active session. Returns the stored account set.

    This does not call `login()`: its `user_logged_in` receivers restamp the session creation time and
    the re-auth time, which would extend the session and open the sensitive-action window.
    """
    remaining_keys = [key for key in parked.usable_keys if key != account.session_key]

    active_session = request.session
    if request.user.is_authenticated:
        remaining_keys = [_park(request), *remaining_keys]
    elif active_session.session_key is not None:
        # An anonymous session holds only an unfinished login, which nothing can resume after the switch.
        active_session.delete()

    activated_session = SessionStore(account.session_key)
    # A loaded store saves only when modified. Saving it makes SessionMiddleware send the new session
    # cookie, and it extends the row's expiry the way any active session's is extended.
    activated_session.modified = True
    request.session = activated_session
    request.user = account.user

    # Defense in depth for a page that holds its CSRF token. The web app reads the cookie on every
    # request, so ExpectedUserMiddleware and the tab reload are what stop its stale tabs.
    rotate_token(request)

    return store_account_set(
        AccountSet(
            key=account_set.key,
            session_keys=remaining_keys[: MAX_SIGNED_IN_ACCOUNTS - 1],
            user_ids=_with_user(account_set.user_ids, account.user.pk),
        )
    )


def _with_user(user_ids: list[int], user_id: int) -> list[int]:
    return user_ids if user_id in user_ids else [*user_ids, user_id]
