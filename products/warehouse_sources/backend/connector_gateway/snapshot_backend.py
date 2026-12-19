"""An integrations SDK storage backend that serves the integration rows that Django sent with one connector call.

The connector gateway service has no database. Install the backend for one call:

    with use_backend(SnapshotBackend(team_id=request.team.team_id, snapshots=request.config.integrations)):
        ...

`use_backend` swaps the backend of the whole process, so the service must run one call at a time in each
process. A read returns a snapshot. A token refresh raises `TokenRefreshRequired`, and every other write
raises `UnsupportedSnapshotOperation`, as does a read of the rows of every team. No method queries a database.

Some connectors catch every exception, `TokenRefreshRequired` too. After the call, the service reads
`refresh_requested_ids` and answers with a `TokenRefreshError` when it is not empty, whatever the connector
returned.
"""

import copy
import builtins
from collections.abc import Iterable, Sequence
from dataclasses import replace
from datetime import UTC, datetime
from typing import NoReturn

from posthog.integrations.backend.protocol import NewIntegration, RowFilter, RowScope, SourceRows, TokenRefresh
from posthog.integrations.contracts import (
    SOURCE_MARKER_CONFIG_KEY,
    ConfigValue,
    CrossTeamFilter,
    FrozenIntegrationRecord,
    IntegrationNotFound,
    IntegrationPatch,
    IntegrationRecord,
    RepositoryCache,
    UpdatedRows,
)
from posthog.models.integration.oauth import OauthIntegration

from products.warehouse_sources.backend.connector_gateway.contract import IntegrationSnapshot, TokenRefreshRequired

# A snapshot does not carry the creation time, the creator or the display name, because connectors do not read them.
_UNKNOWN_CREATED_AT = datetime.fromtimestamp(0, tz=UTC)


class UnsupportedSnapshotOperation(RuntimeError):
    """A connector tried to write an integration row, or to read the rows of every team."""


def _record(team_id: int, snapshot: IntegrationSnapshot) -> FrozenIntegrationRecord:
    return FrozenIntegrationRecord(
        id=snapshot.id,
        reference=snapshot.reference,
        team_id=team_id,
        kind=snapshot.kind,
        integration_id=snapshot.integration_id,
        config=dict(snapshot.config),
        sensitive_config=dict(snapshot.sensitive_config),
        errors=snapshot.errors,
        created_at=_UNKNOWN_CREATED_AT,
        created_by_id=None,
        auth_type=snapshot.auth_type,
        display_name="",
    )


def _same_value(stored: object, value: ConfigValue) -> bool:
    # The same comparison as a `jsonb` equality in Postgres: a bool is never a number, and an int
    # equals a float of the same value.
    if isinstance(stored, bool) or isinstance(value, bool):
        return isinstance(stored, bool) and isinstance(value, bool) and stored == value
    if isinstance(stored, int | float) and isinstance(value, int | float):
        return stored == value
    return type(stored) is type(value) and stored == value


def _in_scope(scope: RowScope, record: FrozenIntegrationRecord) -> bool:
    is_source_row = SOURCE_MARKER_CONFIG_KEY in record.config
    if scope.source_rows == SourceRows.EXCLUDE and is_source_row:
        return False
    if scope.source_rows == SourceRows.ONLY and not is_source_row:
        return False
    if scope.kinds is None:
        return True
    for kind in scope.kinds:
        if kind.kind == record.kind:
            return kind.auth_types is None or record.auth_type in {auth_type.value for auth_type in kind.auth_types}
    return False


def _matches(row_filter: RowFilter, record: FrozenIntegrationRecord) -> bool:
    if row_filter.team_id is not None and record.team_id != row_filter.team_id:
        return False
    if row_filter.team_ids is not None and record.team_id not in row_filter.team_ids:
        return False
    if row_filter.external_id is not None and record.integration_id != row_filter.external_id:
        return False
    return all(
        key in record.config and _same_value(record.config[key], value) for key, value in row_filter.where.items()
    )


def _lookup_id(value: object) -> int | None:
    # Django converts an id with `int()` and finds no row when that fails.
    try:
        return int(value)  # type: ignore[call-overload]
    except (TypeError, ValueError):
        return None


def _unsupported(operation: str) -> NoReturn:
    raise UnsupportedSnapshotOperation(f"The connector gateway cannot run {operation} on integration rows")


class SnapshotBackend:
    """The integration rows of one team that Django resolved for one connector call."""

    def __init__(self, *, team_id: int, snapshots: Iterable[IntegrationSnapshot]) -> None:
        self._team_id = team_id
        self._rows = {snapshot.id: _record(team_id, snapshot) for snapshot in snapshots}
        self._refresh_requested_ids: set[int] = set()

    @property
    def refresh_requested_ids(self) -> frozenset[int]:
        """The rows for which a connector asked for a token refresh during the call."""
        return frozenset(self._refresh_requested_ids)

    @staticmethod
    def _copy(record: FrozenIntegrationRecord) -> FrozenIntegrationRecord:
        # A caller that changes a returned dict must not change the snapshot that a later read returns.
        return replace(
            record,
            config=copy.deepcopy(dict(record.config)),
            sensitive_config=copy.deepcopy(dict(record.sensitive_config)),
        )

    def _row(self, scope: RowScope, team_id: int, id: object) -> FrozenIntegrationRecord:
        key = _lookup_id(id)
        record = None if key is None else self._rows.get(key)
        if record is None or record.team_id != team_id or not _in_scope(scope, record):
            raise IntegrationNotFound(f"No integration {id!r} in {scope!r} for team {team_id}")
        return record

    def _selected(self, scope: RowScope, row_filter: RowFilter) -> builtins.list[FrozenIntegrationRecord]:
        # A filter without a team reads the rows of every team. The snapshot holds the rows of one team,
        # so its answer would be wrong without an error.
        if row_filter.team_id is not None:
            team_ids = {row_filter.team_id}
        elif row_filter.team_ids is not None:
            team_ids = set(row_filter.team_ids)
        else:
            _unsupported("a read of the rows of every team")
        if not team_ids <= {self._team_id}:
            _unsupported("a read of the rows of other teams")
        rows = [record for record in self._rows.values() if _in_scope(scope, record) and _matches(row_filter, record)]
        return sorted(rows, key=lambda record: (record.created_at, record.id))

    def get(self, scope: RowScope, *, team_id: int, id: int) -> IntegrationRecord:
        return self._copy(self._row(scope, team_id, id))

    def get_many(self, scope: RowScope, *, team_id: int, ids: Sequence[int]) -> dict[int, IntegrationRecord]:
        # Like Django, an id that `int()` cannot convert raises.
        wanted = {int(id) for id in ids}
        return {
            record.id: self._copy(record)
            for record in self._selected(scope, RowFilter(team_id=team_id))
            if record.id in wanted
        }

    def find(self, scope: RowScope, row_filter: RowFilter) -> IntegrationRecord | None:
        rows = self._selected(scope, row_filter)
        return self._copy(rows[0]) if rows else None

    def list(
        self, scope: RowScope, row_filter: RowFilter, *, newest_first: bool = False
    ) -> builtins.list[IntegrationRecord]:
        rows = self._selected(scope, row_filter)
        return [self._copy(record) for record in (reversed(rows) if newest_first else rows)]

    def exists(self, scope: RowScope, row_filter: RowFilter) -> bool:
        return bool(self._selected(scope, row_filter))

    def count(self, scope: RowScope, row_filter: RowFilter) -> int:
        return len(self._selected(scope, row_filter))

    def count_by_external_ids(self, scope: RowScope, *, external_ids: Sequence[str]) -> dict[str, int]:
        # The answer covers every team, and a snapshot holds the rows of one team only.
        _unsupported("count_by_external_ids")

    def get_by_external_id(self, scope: RowScope, *, external_id: str, id: int) -> IntegrationRecord:
        record = self._row(scope, self._team_id, id)
        if record.integration_id != external_id:
            raise IntegrationNotFound(f"No integration {id!r} with external id {external_id!r} in {scope!r}")
        return self._copy(record)

    def list_across_teams(
        self, scope: RowScope, cross_team_filter: CrossTeamFilter
    ) -> builtins.list[IntegrationRecord]:
        _unsupported("list_across_teams")

    def create(self, new: NewIntegration) -> IntegrationRecord:
        _unsupported("create")

    def upsert(self, scope: RowScope, new: NewIntegration) -> tuple[IntegrationRecord, bool]:
        _unsupported("upsert")

    def update(self, scope: RowScope, *, team_id: int, id: int, patch: IntegrationPatch) -> IntegrationRecord:
        _unsupported("update")

    def delete(self, scope: RowScope, *, team_id: int, id: int) -> None:
        _unsupported("delete")

    def change_external_id(self, scope: RowScope, *, team_id: int, id: int, external_id: str) -> IntegrationRecord:
        _unsupported("change_external_id")

    def update_by_external_id(self, scope: RowScope, *, external_id: str, patch: IntegrationPatch) -> int:
        _unsupported("update_by_external_id")

    def delete_by_external_id(self, scope: RowScope, *, external_id: str) -> int:
        _unsupported("delete_by_external_id")

    def refresh_access_token(
        self, scope: RowScope, *, team_id: int, id: int, stale_access_token: str | None
    ) -> TokenRefresh:
        # The same decision as `DjangoBackend`, but a refresh that it needs goes back to Django.
        record = self._row(scope, team_id, id)
        stale = stale_access_token is not None and _stored_access_token(record) == stale_access_token
        if not (stale or OauthIntegration(record).access_token_expired()):
            return TokenRefresh(record=self._copy(record), result="fresh")
        if record.errors:
            # Django refreshes every expiring row before the call and again after a `TokenRefreshError`.
            # A row that still has an error failed that refresh, so the connector gets the failed row,
            # as from `DjangoBackend`, and can raise its reconnect error.
            return TokenRefresh(record=self._copy(record), result="error")
        self._refresh_requested_ids.add(record.id)
        raise TokenRefreshRequired(record.id)

    def update_where(self, scope: RowScope, row_filter: RowFilter, patch: IntegrationPatch) -> UpdatedRows:
        _unsupported("update_where")

    def get_repository_cache(self, scope: RowScope, *, team_id: int, id: int) -> RepositoryCache:
        _unsupported("get_repository_cache")

    def set_repository_cache(
        self,
        scope: RowScope,
        *,
        team_id: int,
        id: int,
        repositories: builtins.list[dict[str, object]] | None,
        updated_at: datetime,
    ) -> None:
        _unsupported("set_repository_cache")

    def expire_repository_cache_by_external_id(self, scope: RowScope, *, external_id: str) -> int:
        _unsupported("expire_repository_cache_by_external_id")


def _stored_access_token(record: FrozenIntegrationRecord) -> str:
    # Compare the stored value as it is, so an unreadable token still matches the token that the caller holds.
    return record.sensitive_config.get("access_token") or ""


__all__ = ["SnapshotBackend", "UnsupportedSnapshotOperation"]
