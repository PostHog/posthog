"""Custom source OAuth2 rows that Django resolved before a connector call, for a process with no database.

Install the snapshots for one call:

    with use_custom_oauth2_snapshots(team_id=request.team.team_id, snapshots=request.config.custom_oauth2_integrations):
        ...

While snapshots are installed, `CustomSource` reads the OAuth2 row from them and makes no ORM call.
Without them it reads and writes the row through the ORM, as in the web process.
"""

import uuid
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Optional

from products.warehouse_sources.backend.connector_gateway.contract import CustomOAuth2Snapshot, TokenRefreshRequired
from products.warehouse_sources.backend.models.custom_oauth2_integration import (
    CustomOAuth2Integration,
    custom_oauth2_token_expired,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.common.rest_source.auth import (
    OAuth2AuthRequestError,
)


class CustomOAuth2SnapshotMismatch(RuntimeError):
    """The call needs an OAuth2 row write that Django must do before the call, and Django did not do it."""


def check_integration_binding(
    *,
    created_by_id: Optional[int],
    bound_source_id: object,
    source_id: Optional[str],
    forbid_bound: bool,
    owner_user_id: Optional[int],
) -> bool:
    """Fail closed unless the row may back the call. True when the unbound row must first be claimed for `source_id`.

    See `_authorize_integration_for_source` in `source.py` for the rules. A rejection raises
    `CustomOAuth2Integration.DoesNotExist`, so each caller shows its usual "credentials are gone" error.
    """
    foreign_unbound = owner_user_id is not None and created_by_id != owner_user_id
    if source_id is not None:
        if bound_source_id is None:
            if foreign_unbound:
                raise CustomOAuth2Integration.DoesNotExist("OAuth2 integration is not available for this source.")
            return True
        if str(bound_source_id) != str(source_id):
            raise CustomOAuth2Integration.DoesNotExist("OAuth2 integration is not bound to this source.")
    elif forbid_bound:
        if bound_source_id is not None:
            raise CustomOAuth2Integration.DoesNotExist("OAuth2 integration is already bound to another source.")
        if foreign_unbound:
            raise CustomOAuth2Integration.DoesNotExist("OAuth2 integration is not available for this source.")
    return False


def _normalized_id(integration_id: object) -> Optional[str]:
    try:
        return str(uuid.UUID(str(integration_id)))
    except ValueError:
        return None


class CustomOAuth2Snapshots:
    """The Custom source OAuth2 rows of one team that Django resolved for one connector call."""

    def __init__(self, *, team_id: int, snapshots: Iterable[CustomOAuth2Snapshot]) -> None:
        self._team_id = team_id
        self._rows: dict[str, CustomOAuth2Snapshot] = {}
        for snapshot in snapshots:
            key = _normalized_id(snapshot.id)
            if key is not None:
                self._rows[key] = snapshot

    def get(self, integration_id: object, team_id: int) -> CustomOAuth2Snapshot:
        key = _normalized_id(integration_id)
        snapshot = None if key is None or team_id != self._team_id else self._rows.get(key)
        if snapshot is None:
            raise CustomOAuth2Integration.DoesNotExist(f"Invalid integration id: {integration_id!r}")
        return snapshot

    def authorized(
        self,
        integration_id: object,
        team_id: int,
        *,
        source_id: Optional[str],
        forbid_bound: bool,
        owner_user_id: Optional[int],
    ) -> CustomOAuth2Snapshot:
        snapshot = self.get(integration_id, team_id)
        must_claim = check_integration_binding(
            created_by_id=snapshot.created_by_id,
            bound_source_id=snapshot.external_data_source_id,
            source_id=source_id,
            forbid_bound=forbid_bound,
            owner_user_id=owner_user_id,
        )
        if must_claim:
            # Django claims an unbound row for the source before the call. A snapshot of a row that is
            # still unbound means it did not, and a claim needs the database, so fail closed.
            raise CustomOAuth2Integration.DoesNotExist("OAuth2 integration is not bound to this source.")
        return snapshot

    @staticmethod
    def access_token(snapshot: CustomOAuth2Snapshot) -> str:
        """The token that `CustomOAuth2Integration.get_access_token()` would return, without a mint.

        Raises the refresh error that Django recorded, or `TokenRefreshRequired` when the token is due
        for a refresh that Django has not done.
        """
        refreshed_at = snapshot.config.get("refreshed_at")
        if snapshot.access_token and not custom_oauth2_token_expired(
            snapshot.token_expiry, refreshed_at if isinstance(refreshed_at, int) else None
        ):
            return snapshot.access_token
        if snapshot.refresh_error is not None:
            raise OAuth2AuthRequestError(
                snapshot.refresh_error.message,
                error_code=snapshot.refresh_error.error_code,
                is_permanent=snapshot.refresh_error.is_permanent,
            )
        raise TokenRefreshRequired(snapshot.id)


_installed: ContextVar[Optional[CustomOAuth2Snapshots]] = ContextVar("custom_oauth2_snapshots", default=None)


def installed_custom_oauth2_snapshots() -> Optional[CustomOAuth2Snapshots]:
    return _installed.get()


@contextmanager
def use_custom_oauth2_snapshots(
    *, team_id: int, snapshots: Iterable[CustomOAuth2Snapshot]
) -> Iterator[CustomOAuth2Snapshots]:
    store = CustomOAuth2Snapshots(team_id=team_id, snapshots=snapshots)
    token = _installed.set(store)
    try:
        yield store
    finally:
        _installed.reset(token)


__all__ = [
    "CustomOAuth2SnapshotMismatch",
    "CustomOAuth2Snapshots",
    "check_integration_binding",
    "installed_custom_oauth2_snapshots",
    "use_custom_oauth2_snapshots",
]
