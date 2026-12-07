from collections.abc import Collection, Iterable
from typing import TYPE_CHECKING, Optional

from rest_framework.exceptions import PermissionDenied
from rest_framework.request import Request

from posthog.schema import QueryStatus

from posthog.hogql.database.database import (
    READ_SCOPE_QUERY_STATUS_LABEL_PREFIX,
    access_controlled_posthog_tables,
    denied_posthog_table_scopes,
)

from posthog.auth import PersonalAPIKeyAuthentication
from posthog.exceptions import InsufficientScope
from posthog.permissions import get_authenticator_scopes, scopes_caller_lacks
from posthog.scopes.catalog import translate_renamed_scopes
from posthog.scopes.checks import scopes_not_covered

if TYPE_CHECKING:
    from posthog.models import Team, User
    from posthog.shared_link_user import SharedLinkUser
    from posthog.synthetic_user import SyntheticUser


def request_credential_denied_scopes(request: Request) -> set[str]:
    """The gated product resources the request's credential lacks the read scope for, such as a personal API key
    without `tracing:read`. Empty for a session, which carries its user's access and nothing narrower."""
    return credential_denied_read_scopes(get_authenticator_scopes(getattr(request, "successful_authenticator", None)))


def request_personal_api_key_id(request: Request) -> Optional[str]:
    authenticator = getattr(request, "successful_authenticator", None)
    return authenticator.personal_api_key.id if isinstance(authenticator, PersonalAPIKeyAuthentication) else None


def credential_denied_read_scopes(held_scopes: Optional[Iterable[str]]) -> set[str]:
    """The gated product resources a credential holding `held_scopes` lacks the read scope for. None is a
    credential with no scope list of its own, such as a session, and is denied nothing."""
    if held_scopes is None:
        return set()
    held = translate_renamed_scopes(held_scopes)
    if "*" in held:
        return set()
    return {
        scope
        for scope in set(access_controlled_posthog_tables().values())
        if scopes_not_covered(held, [f"{scope}:read"])
    }


def unreadable_read_scopes(
    team: "Team",
    principal: "Optional[User | SyntheticUser | SharedLinkUser]",
    request: Optional[Request] = None,
) -> set[str]:
    """The gated resources this caller may not read: what its credential lacks, plus what its user is denied.

    For checking many stored results in one request: compute this once, then compare each result's read scopes.
    """
    if principal is None:
        return set(access_controlled_posthog_tables().values())
    credential_denied = request_credential_denied_scopes(request) if request is not None else set()
    return credential_denied | denied_posthog_table_scopes(team, principal)


def read_scopes_from_labels(labels: Optional[Iterable[str]]) -> set[str]:
    return {
        label.removeprefix(READ_SCOPE_QUERY_STATUS_LABEL_PREFIX)
        for label in labels or []
        if label.startswith(READ_SCOPE_QUERY_STATUS_LABEL_PREFIX)
    }


def assert_read_scopes_readable(
    read_scopes: Collection[str],
    team: "Team",
    principal: "Optional[User | SyntheticUser | SharedLinkUser]",
    request: Optional[Request] = None,
) -> None:
    """Raise unless the principal may read every resource a stored result was computed from.

    The run that produced the result may have had no user, or a different one, so this is the only
    check between its rows and whoever polls for them. No principal means nobody to check, so deny.
    """
    if not read_scopes:
        return
    missing = scopes_caller_lacks(request, [f"{scope}:read" for scope in sorted(read_scopes)])
    if missing:
        raise InsufficientScope(missing, detail=f"This result also needs: {', '.join(missing)}.")
    if principal is None or not denied_posthog_table_scopes(team, principal).isdisjoint(read_scopes):
        raise PermissionDenied("You don't have access to the data this result was read from.")


def read_scopes_readable(
    read_scopes: Collection[str],
    team: "Team",
    principal: "Optional[User | SyntheticUser | SharedLinkUser]",
    request: Optional[Request] = None,
) -> bool:
    try:
        assert_read_scopes_readable(read_scopes, team, principal, request)
    except PermissionDenied:
        return False
    return True


def assert_query_status_readable(
    status: QueryStatus,
    team: "Team",
    principal: "Optional[User | SyntheticUser | SharedLinkUser]",
    request: Optional[Request] = None,
) -> None:
    assert_read_scopes_readable(read_scopes_from_labels(status.labels), team, principal, request)
