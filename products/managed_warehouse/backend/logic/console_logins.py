"""Trino logins of the warehouse for the console.

The console may change every login except root, which has its own password reset.

hogtower is the only store of these logins and their password hashes. PostHog never keeps or logs a
password: a new password goes from hogtower's response to the caller once.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import structlog

from posthog.models.team import Team

from products.managed_warehouse.backend.facade.contracts import (
    ControlPlaneRejectedError,
    ControlPlaneUnavailableError,
    ControlPlaneUpstreamError,
    InvalidLoginNameError,
    InvalidLoginTeamError,
    LoginAlreadyExistsError,
    LoginKind,
    LoginMode,
    LoginNotFoundError,
    ProtectedLoginError,
    WarehouseLogin,
    WarehouseLoginCredential,
    WarehouseNotFoundError,
)
from products.managed_warehouse.backend.logic.console_upstream import call_control_plane, malformed_body_guard
from products.managed_warehouse.backend.presentation import hogtower

logger = structlog.get_logger(__name__)

ROOT_USERNAME = "root"
ACTIVITY_DAYS = 30
# Prefix of the project logins the console derives (posthog_team_<id>, posthog_team_<id>_rw). Named logins
# may not use it, so they cannot collide with those.
RESERVED_LOGIN_PREFIX = "posthog_"
# The kinds that can sign in to Trino, for a control plane that does not say so per login.
KINDS_WITH_TRINO_FALLBACK: frozenset[LoginKind] = frozenset({"root", "other"})


def _is_root(username: str) -> bool:
    return username.lower() == ROOT_USERNAME


def _team_names(organization_id: str, users: list[dict[str, Any]]) -> dict[int, str]:
    ids = {int(u["team_id"]) for u in users if u.get("team_id") is not None}
    return dict(Team.objects.filter(pk__in=ids, organization_id=organization_id).values_list("pk", "name"))


def _scope_label(user: dict[str, Any], team_names: dict[int, str]) -> str:
    if _is_root(user["username"]):
        return "Root"
    team_id = user.get("team_id")
    project = team_names.get(int(team_id), f"project {team_id}") if team_id is not None else None
    match user.get("access_mode"):
        case "project_reader":
            return f"Read only · {project}"
        case "project_user":
            return f"Read and write · {project}"
        case _:
            return "Full access"


def _kind(user: dict[str, Any]) -> LoginKind:
    if _is_root(user["username"]):
        return "root"
    match user.get("access_mode"):
        case "project_reader":
            return "project_reader"
        case "project_user":
            return "project_user"
        case _:
            return "other"


def _works_with_trino(user: dict[str, Any], kind: LoginKind) -> bool:
    if "trino_username" not in user:
        # A control plane that does not report it: only the logins that are not project-scoped can sign in.
        return kind in KINDS_WITH_TRINO_FALLBACK
    return bool(user["trino_username"])


def _login(user: dict[str, Any], team_names: dict[int, str], activity: dict[str, int] | None) -> WarehouseLogin:
    """``activity`` is None when the login's activity is unknown."""
    kind = _kind(user)
    return WarehouseLogin(
        username=str(user["username"]),
        kind=kind,
        team_id=int(user["team_id"]) if user.get("team_id") is not None else None,
        scope_label=_scope_label(user, team_names),
        disabled=bool(user.get("disabled")),
        created_at=user.get("created_at"),
        updated_at=user.get("updated_at"),
        queries_30d=activity.get("queries", 0) if activity is not None else None,
        billable_bytes_30d=activity.get("billable_bytes", 0) if activity is not None else None,
        works_with_trino=_works_with_trino(user, kind),
    )


def _activity_by_principal(organization_id: str) -> tuple[dict[str, dict[str, int]], bool]:
    """Activity per principal, and whether a principal missing from it has unknown activity.

    Activity is unknown for every principal when the request fails, and for the principals that the
    control plane folded into its ``__other__`` row.
    """
    today = datetime.now(UTC).date()
    try:
        body = call_control_plane(
            lambda: hogtower.get_usage(
                organization_id,
                # The window includes today, so it starts one day fewer than its length back.
                date_from=today - timedelta(days=ACTIVITY_DAYS - 1),
                date_to=today + timedelta(days=1),
                group_by="principal",
                timeout=hogtower.CONSOLE_SECONDARY_TIMEOUT_SECONDS,
            )
        )
        with malformed_body_guard():
            rows = body.get("compute", [])
            folded = any(row["key"] == "__other__" for row in rows)
            return {
                str(row["key"]): {
                    "queries": int(row["queries"] or 0),
                    "billable_bytes": int(row["billable_bytes"] or 0),
                }
                for row in rows
                if row["key"] != "__other__"
            }, folded
    except (
        ControlPlaneUpstreamError,
        ControlPlaneUnavailableError,
        ControlPlaneRejectedError,
        WarehouseNotFoundError,
    ):
        # Activity is extra context. A login list without it is still useful.
        logger.warning("managed_warehouse_login_activity_unavailable", organization_id=organization_id)
        return {}, True


def list_logins(organization_id: str) -> list[WarehouseLogin]:
    users = call_control_plane(lambda: hogtower.list_users(organization_id)).get("users", [])
    activity, missing_is_unknown = _activity_by_principal(organization_id)
    no_activity: dict[str, int] | None = None if missing_is_unknown else {}
    with malformed_body_guard():
        team_names = _team_names(organization_id, users)
        return [_login(u, team_names, activity.get(str(u["username"]), no_activity)) for u in users]


def _credential(organization_id: str, body: dict[str, Any]) -> WarehouseLoginCredential:
    # `from None` in the guard keeps this frame, which holds the password, out of the error chain.
    with malformed_body_guard():
        user = body["user"]
        return WarehouseLoginCredential(
            login=_login(user, _team_names(organization_id, [user]), None), password=str(body["password"])
        )


def _require_changeable_login(organization_id: str, username: str) -> None:
    """Allow a change only to a login that exists and is not root."""
    users = call_control_plane(lambda: hogtower.list_users(organization_id)).get("users", [])
    with malformed_body_guard():
        user = next((u for u in users if u["username"] == username), None)
        if user is None:
            raise LoginNotFoundError("The warehouse has no login with that name")
    if _is_root(username):
        raise ProtectedLoginError(
            "The root login can't be changed here. To change the root password, use the root password "
            "reset in the warehouse settings."
        )


def create_project_login(
    organization_id: str, *, team_id: int, mode: LoginMode, acting_user_id: int
) -> WarehouseLoginCredential:
    """Create the project's login for ``mode``, or give it a new password when it exists."""
    if not Team.objects.filter(pk=team_id, organization_id=organization_id).exists():
        raise InvalidLoginTeamError("That project does not belong to this organization")
    body = call_control_plane(lambda: hogtower.put_project_login(organization_id, team_id, mode))
    credential = _credential(organization_id, body)
    logger.info(
        "managed_warehouse_login_created_or_rotated",
        organization_id=organization_id,
        username=credential.login.username,
        team_id=team_id,
        user_id=acting_user_id,
    )
    return credential


def create_full_access_login(organization_id: str, *, username: str, acting_user_id: int) -> WarehouseLoginCredential:
    """Create a named login that can read and write every project of the warehouse."""
    if _is_root(username):
        raise InvalidLoginNameError("The name root is reserved. Choose another name.")
    if username.lower().startswith(RESERVED_LOGIN_PREFIX):
        raise InvalidLoginNameError(f"Names starting with {RESERVED_LOGIN_PREFIX} are reserved. Choose another name.")
    body = call_control_plane(lambda: hogtower.create_user(organization_id, username), conflict=LoginAlreadyExistsError)
    credential = _credential(organization_id, body)
    logger.info(
        "managed_warehouse_login_created", organization_id=organization_id, username=username, user_id=acting_user_id
    )
    return credential


def rotate_login(organization_id: str, username: str, *, acting_user_id: int) -> WarehouseLoginCredential:
    _require_changeable_login(organization_id, username)
    body = call_control_plane(
        lambda: hogtower.patch_user(organization_id, username, rotate_password=True), not_found=LoginNotFoundError
    )
    credential = _credential(organization_id, body)
    logger.info(
        "managed_warehouse_login_rotated", organization_id=organization_id, username=username, user_id=acting_user_id
    )
    return credential


def set_login_disabled(organization_id: str, username: str, *, disabled: bool, acting_user_id: int) -> WarehouseLogin:
    _require_changeable_login(organization_id, username)
    body = call_control_plane(
        lambda: hogtower.patch_user(organization_id, username, disabled=disabled), not_found=LoginNotFoundError
    )
    logger.info(
        "managed_warehouse_login_disabled_changed",
        organization_id=organization_id,
        username=username,
        disabled=disabled,
        user_id=acting_user_id,
    )
    with malformed_body_guard():
        user = body["user"]
        return _login(user, _team_names(organization_id, [user]), None)


def delete_login(organization_id: str, username: str, *, acting_user_id: int) -> None:
    _require_changeable_login(organization_id, username)
    call_control_plane(
        lambda: hogtower.delete_user(organization_id, username), not_found=LoginNotFoundError, expect_json=False
    )
    logger.info(
        "managed_warehouse_login_deleted", organization_id=organization_id, username=username, user_id=acting_user_id
    )
