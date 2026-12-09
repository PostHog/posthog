"""The `StorageBackend` that keeps the rows in the credentials service and reads them over HTTP.

The routes are in `services/credentials-service` ("Integrations API" in its README). The service
returns no secret from a plain read, so a team read loads the secrets of its rows with
`POST /resolve`, and an in-process cache holds those results for a short time.

`change_external_id`, `refresh_access_token`, `count_by_external_ids`, `update_where` and the
repository cache operations have no route yet. They raise `NotImplementedError`, and
`test_backends.py` skips their cases for this backend.
"""

import copy
import json
import time
import uuid
import builtins
import threading
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping, Sequence
from dataclasses import field
from datetime import datetime
from enum import StrEnum
from typing import Any
from urllib.parse import quote

import requests
from cachetools import TTLCache

from posthog.credentials_service.callers import CredentialsCaller
from posthog.dataclasses import frozen
from posthog.integrations.backend.protocol import (
    KindScope,
    NewIntegration,
    RowFilter,
    RowScope,
    SourceRows,
    TokenRefresh,
)
from posthog.integrations.backend.service_transport import (
    REQUEST_ATTEMPTS,
    REQUEST_TIMEOUT_SECONDS,
    IntegrationServiceError,
    ReplayBudget,
    ServiceTransport,
    _VersionMismatch,
)
from posthog.integrations.contracts import (
    SOURCE_MARKER_CONFIG_KEY,
    CrossTeamFilter,
    FrozenIntegrationRecord,
    IntegrationNotFound,
    IntegrationPatch,
    IntegrationRecord,
    RepositoryCache,
    UpdatedRows,
)
from posthog.integrations.secret_reads import UndecryptedIntegrationSecretError
from posthog.models.integration.auth_types import effective_auth_type
from posthog.models.integration.model import Integration

# The largest page and the largest ref list that one request can ask for.
PAGE_SIZE = 1000
MAX_REFS_PER_REQUEST = 200
# A write reads the row, checks the scope, and sends the version it read in `If-Match`. A
# concurrent write changes the version, so the backend reads the row again.
WRITE_ATTEMPTS = 3
RESOLVE_CACHE_TTL_SECONDS = 60
RESOLVE_CACHE_MAX_ROWS = 10_000


class _SecretsUnavailable(Mapping[str, Any]):
    """The secrets of a record that the backend cannot give. Every read raises."""

    def _error(self) -> Exception:
        return NotImplementedError()

    def __getitem__(self, key: str) -> Any:
        raise self._error()

    def __iter__(self) -> Iterator[str]:
        raise self._error()

    def __len__(self) -> int:
        raise self._error()

    # Records compare their fields. A comparison must not read the secrets.
    def __eq__(self, other: object) -> bool:
        return type(other) is type(self)

    def __hash__(self) -> int:
        return hash(type(self))


class _UnreadableSecrets(_SecretsUnavailable):
    """The service cannot decrypt the secrets of the row. Like `Integration.access_token`, a read raises."""

    def _error(self) -> Exception:
        return UndecryptedIntegrationSecretError()


class _WithheldSecrets(_SecretsUnavailable):
    """`list_across_teams` and a backend from `without_secrets` return no secrets."""

    def _error(self) -> Exception:
        return IntegrationServiceError(
            "secrets_withheld", "This read returns rows without secrets. Read the row with get."
        )


class ServiceRowLimitExceeded(IntegrationServiceError):
    """A read of a backend from `without_secrets(max_rows=...)` matched more rows than its limit."""

    def __init__(self, max_rows: int) -> None:
        super().__init__("too_many_rows", f"The read matched more than {max_rows} rows")
        self.max_rows = max_rows


class ServiceScopeMismatch(IntegrationServiceError):
    """The service returned a row outside the teams or scope requested by the call."""

    def __init__(self) -> None:
        super().__init__("outside_requested_scope", "The service returned a row outside the requested scope")


class RowBudget:
    """Raw-row budget shared across every page and group of one read or shadow job."""

    def __init__(self, max_rows: int) -> None:
        self.max_rows = max_rows
        self.remaining = max_rows

    def page_size(self, requested: int | None = None) -> int:
        allowed = min(PAGE_SIZE, self.remaining + 1)
        return allowed if requested is None else min(requested, allowed)

    def charge(self, row_count: int) -> None:
        self.remaining -= row_count
        if self.remaining < 0:
            raise ServiceRowLimitExceeded(self.max_rows)


class UnreturnedSecrets(StrEnum):
    """Why a record of this backend holds no secrets."""

    UNREADABLE = "unreadable"
    WITHHELD = "withheld"


# eq=False keeps the `__eq__` and the `__hash__` of the parent. A generated hash would hash the config dict and fail.
@frozen(eq=False)
class ServiceIntegrationRecord(FrozenIntegrationRecord):
    """A record of this backend. `source_version` is the Django `row_version` that the service row was copied from.

    None when the service row has no Django source, or the service does not send the field.
    """

    source_version: int | None = None


@frozen
class _Resolved:
    """One row and its secrets, as `POST /resolve` returned them."""

    record: Mapping[str, Any]
    # None when the service cannot decrypt the secrets.
    credentials: Mapping[str, Any] | None = field(repr=False)
    # When the access token of the row expires, in seconds since the epoch.
    expires_at: float | None


class _ResolveCache:
    """The `resolve` results of each (team, ref), for a short time. Never past `expires_at`."""

    def __init__(self, clock: Callable[[], float]) -> None:
        self._clock = clock
        self._entries: TTLCache[tuple[int, str], _Resolved] = TTLCache(
            maxsize=RESOLVE_CACHE_MAX_ROWS, ttl=RESOLVE_CACHE_TTL_SECONDS, timer=clock
        )
        self._lock = threading.Lock()
        # Counts invalidations, so a resolve that started before one does not store what it read.
        self._generation = 0

    def generation(self) -> int:
        with self._lock:
            return self._generation

    def get(self, team_id: int, ref: str) -> _Resolved | None:
        with self._lock:
            resolved = self._entries.get((team_id, ref))
        if resolved is None or (resolved.expires_at is not None and resolved.expires_at <= self._clock()):
            return None
        return resolved

    def put(self, team_id: int, ref: str, resolved: _Resolved, generation: int) -> None:
        if resolved.expires_at is not None and resolved.expires_at <= self._clock():
            return
        with self._lock:
            if generation == self._generation:
                self._entries[(team_id, ref)] = resolved

    def invalidate(self, team_id: int, ref: str) -> None:
        with self._lock:
            self._generation += 1
            self._entries.pop((team_id, ref), None)


def _unsupported(operation: str) -> NotImplementedError:
    return NotImplementedError(f"The credentials service has no route for {operation} yet")


def _lookup_id(value: object) -> int | None:
    # Django converts an id with `int()` and finds no row when that fails.
    try:
        legacy_id = int(value)  # type: ignore[call-overload]
    except (TypeError, ValueError):
        return None
    return legacy_id if legacy_id >= 0 else None


def _chunks(items: Sequence[str], size: int) -> Iterator[Sequence[str]]:
    for start in range(0, len(items), size):
        yield items[start : start + size]


def _timestamp(value: object) -> float | None:
    return datetime.fromisoformat(value).timestamp() if isinstance(value, str) else None


def _display_name(kind: str, external_id: str | None, config: Mapping[str, object]) -> str:
    # The service has its own display name rule. An unsaved model instance gives the same name as
    # `DjangoBackend`, with no query.
    return Integration(kind=kind, integration_id=external_id, config=dict(config)).display_name


def _source_version(body: Mapping[str, Any]) -> int | None:
    value = body.get("source_version")
    # `type() is int` refuses a bool, which is a subclass of int.
    return value if type(value) is int else None


def _to_record(body: Mapping[str, Any], secrets: Mapping[str, Any]) -> ServiceIntegrationRecord:
    legacy_id = body.get("legacy_id")
    if type(legacy_id) is not int:
        # The SDK reads rows by int id. A row that the service created has only a UUID.
        raise IntegrationServiceError("no_legacy_id", f"Integration {body.get('reference')} has no int id")
    kind, external_id, config = body["kind"], body.get("integration_id"), dict(body.get("config") or {})
    return ServiceIntegrationRecord(
        id=legacy_id,
        reference=str(body["reference"]),
        team_id=int(body["team_id"]),
        kind=kind,
        integration_id=external_id,
        config=config,
        sensitive_config=secrets,
        errors=body.get("errors") or "",
        created_at=datetime.fromisoformat(body["created_at"]),
        created_by_id=body.get("created_by_id"),
        auth_type=str(body["auth_type"]),
        display_name=_display_name(kind, external_id, config),
        source_version=_source_version(body),
    )


def _sort_key(body: Mapping[str, Any]) -> tuple[datetime, int]:
    return datetime.fromisoformat(body["created_at"]), body.get("legacy_id") or 0


def _in_scope(scope: RowScope, body: Mapping[str, Any]) -> bool:
    is_source_row = bool(body.get("is_source_row"))
    if scope.source_rows == SourceRows.EXCLUDE and is_source_row:
        return False
    if scope.source_rows == SourceRows.ONLY and not is_source_row:
        return False
    if scope.kinds is None:
        return True
    for kind in scope.kinds:
        if kind.kind == body.get("kind"):
            return kind.auth_types is None or body.get("auth_type") in {
                auth_type.value for auth_type in kind.auth_types
            }
    return False


@frozen
class _KindGroup:
    """Kinds that share one set of auth types. None reaches every kind, or every auth type."""

    kinds: builtins.list[str] | None
    auth_types: builtins.list[str] | None


def _kind_groups(scope: RowScope) -> builtins.list[_KindGroup]:
    """The kind groups of the scope. The service filters on kinds and on auth types, each on its own."""
    if scope.kinds is None:
        return [_KindGroup(kinds=None, auth_types=None)]
    groups: dict[frozenset[str] | None, builtins.list[str]] = {}
    for kind in scope.kinds:
        auth_types = None if kind.auth_types is None else frozenset(auth_type.value for auth_type in kind.auth_types)
        # An empty set of auth types reaches no row.
        if auth_types != frozenset():
            groups.setdefault(auth_types, []).append(kind.kind)
    return [
        _KindGroup(kinds=sorted(kinds), auth_types=None if auth_types is None else sorted(auth_types))
        for auth_types, kinds in groups.items()
    ]


def _scope_kinds(scope: RowScope) -> builtins.list[str] | None:
    return None if scope.kinds is None else sorted({kind.kind for kind in scope.kinds})


def _filter_teams(row_filter: RowFilter) -> frozenset[int] | None:
    if row_filter.team_id is not None:
        return frozenset({row_filter.team_id})
    if row_filter.team_ids is not None:
        return frozenset(row_filter.team_ids)
    return None


def _page_size(budget: RowBudget | None, requested: int | None = None) -> int:
    if budget is None:
        return PAGE_SIZE if requested is None else min(PAGE_SIZE, requested)
    return budget.page_size(requested)


def _source_rows_match(source_rows: SourceRows, row: Mapping[str, Any]) -> bool:
    is_source_row = bool(row.get("is_source_row"))
    if source_rows == SourceRows.EXCLUDE:
        return not is_source_row
    if source_rows == SourceRows.ONLY:
        return is_source_row
    return True


def _validate_raw_row(
    row: Mapping[str, Any],
    *,
    team_ids: Collection[int] | None,
    excluded_team_ids: Collection[int],
    kinds: Collection[str] | None,
    auth_types: Collection[str] | None,
    source_rows: SourceRows,
) -> None:
    row_team_id = row.get("team_id")
    if type(row_team_id) is not int:
        raise ServiceScopeMismatch()
    if (team_ids is not None and row_team_id not in team_ids) or row_team_id in excluded_team_ids:
        raise ServiceScopeMismatch()
    if (kinds is not None and row.get("kind") not in kinds) or (
        auth_types is not None and row.get("auth_type") not in auth_types
    ):
        raise ServiceScopeMismatch()
    if not _source_rows_match(source_rows, row):
        raise ServiceScopeMismatch()


def _accept_page(
    results: Sequence[Mapping[str, Any]],
    budget: RowBudget | None,
    *,
    team_ids: Collection[int] | None,
    excluded_team_ids: Collection[int] = (),
    kinds: Collection[str] | None,
    auth_types: Collection[str] | None,
    source_rows: SourceRows,
) -> None:
    for row in results:
        _validate_raw_row(
            row,
            team_ids=team_ids,
            excluded_team_ids=excluded_team_ids,
            kinds=kinds,
            auth_types=auth_types,
            source_rows=source_rows,
        )
    if budget is not None:
        budget.charge(len(results))


class ServiceBackend:
    """The rows in the credentials service. Safe to share between threads."""

    def __init__(
        self,
        *,
        session: requests.Session | None = None,
        caller: CredentialsCaller = CredentialsCaller.INTEGRATIONS,
        clock: Callable[[], float] = time.time,
        timeout_seconds: float = REQUEST_TIMEOUT_SECONDS,
        attempts: int = REQUEST_ATTEMPTS,
        cache_resolved: bool = True,
        claim_scope_kinds: bool = False,
        max_rows: int | None = None,
    ) -> None:
        self._transport = ServiceTransport(
            session=session, caller=caller, timeout_seconds=timeout_seconds, attempts=attempts
        )
        # Only the cache reads `clock`. Tokens always use the real time.
        self._cache = _ResolveCache(clock)
        # False keeps no decrypted secret in memory after a read, and every read sees the current row.
        self._cache_resolved = cache_resolved
        # True names the kinds of the scope in every resolve token, so the service refuses, before it
        # decrypts anything, a request that reaches a row of another kind. The whole request fails.
        self._claim_scope_kinds = claim_scope_kinds
        # A `list` that matches more rows raises before it resolves any secret.
        self._max_rows = max_rows
        self._return_secrets = True
        self._row_limit: int | None = None
        self._row_budget: RowBudget | None = None
        self._team_selector: tuple[int, ...] | None = None

    def without_secrets(
        self,
        *,
        max_rows: int | None = None,
        row_budget: RowBudget | None = None,
        replay_budget: ReplayBudget | None = None,
    ) -> "ServiceBackend":
        """A backend on the same HTTP session whose `find`, `list` and `get_by_external_id` return rows without secrets.

        It never calls `POST /resolve` for these reads. A read of the secrets of its rows raises, as for
        `list_across_teams`. `get` and `get_many` still return the secrets.

        With `max_rows`, every read that lists rows stops at the first row past the limit and raises
        `ServiceRowLimitExceeded`. Each page then asks for at most the remaining budget plus one row.
        """
        backend = copy.copy(self)
        backend._return_secrets = False
        effective = row_budget.max_rows if row_budget is not None and max_rows is None else max_rows
        backend._row_limit = effective
        backend._max_rows = effective
        backend._row_budget = row_budget
        if replay_budget is not None:
            backend._transport = self._transport.with_replay_budget(replay_budget)
        return backend

    def for_teams(self, team_ids: Sequence[int]) -> "ServiceBackend":
        """A backend on the same transport whose reads across teams name only these teams.

        `list_across_teams` keeps only these teams of its filter, and a read by external id sends them
        as `team_id`. A read that names its teams in a `RowFilter` already names them per request.
        """
        backend = copy.copy(self)
        backend._team_selector = tuple(team_ids)
        return backend

    def _selected_teams(self, team_ids: Iterable[int] | None) -> builtins.list[int] | None:
        if self._team_selector is None:
            return None if team_ids is None else builtins.list(team_ids)
        if team_ids is None:
            return builtins.list(self._team_selector)
        return [team_id for team_id in team_ids if team_id in self._team_selector]

    def _budget(self, *, max_rows: int | None = None) -> RowBudget | None:
        if self._row_budget is not None:
            return self._row_budget
        effective = self._row_limit if max_rows is None else max_rows
        return None if effective is None else RowBudget(effective)

    @staticmethod
    def unreturned_secrets(record: IntegrationRecord) -> UnreturnedSecrets | None:
        """Why the record holds no secrets, or None when it holds the secrets that the service returned.

        Returned secrets never hold the keys that `resolve` hides: `refresh_token`, and `client_secret`
        of an OAuth row. See `exposedCredentials` in services/credentials-service/src/integrations/record.ts.
        """
        secrets = record.sensitive_config
        if isinstance(secrets, _WithheldSecrets):
            return UnreturnedSecrets.WITHHELD
        if isinstance(secrets, _UnreadableSecrets) or not isinstance(secrets, Mapping):
            return UnreturnedSecrets.UNREADABLE
        return None

    # Transport

    def _token(
        self,
        operation: str,
        *,
        team_id: int | None,
        kinds: Iterable[str] | None = None,
        refs: Iterable[str] | None = None,
        user_id: int | None = None,
    ) -> Callable[[], str]:
        return self._transport.token(operation, team_id=team_id, kinds=kinds, refs=refs, user_id=user_id)

    def _request(self, method: str, path: str, token: Callable[[], str], **kwargs: Any) -> requests.Response | None:
        return self._transport.request(method, path, token, **kwargs)

    def _json(self, method: str, path: str, token: Callable[[], str], **kwargs: Any) -> Any:
        return self._transport.json(method, path, token, **kwargs)

    # Secrets

    def _resolve(
        self,
        operation: str,
        team_id: int,
        refs: Iterable[str],
        *,
        use_cache: bool = True,
        kinds: Iterable[str] | None = None,
    ) -> dict[str, _Resolved]:
        """The rows of the team with these refs, and their secrets. A ref with no row is missing."""
        use_cache = use_cache and self._cache_resolved
        found: dict[str, _Resolved] = {}
        wanted: builtins.list[str] = []
        for ref in dict.fromkeys(refs):
            cached = self._cache.get(team_id, ref) if use_cache else None
            if cached is not None:
                found[ref] = cached
            else:
                wanted.append(ref)
        for chunk in _chunks(wanted, MAX_REFS_PER_REQUEST):
            generation = self._cache.generation()
            token = self._token(operation, team_id=team_id, refs=chunk, kinds=kinds)
            answer = self._json("POST", "/resolve", token, body={"refs": builtins.list(chunk)})
            resolved = {
                ref: _Resolved(
                    record=item["record"], credentials=item["credentials"], expires_at=_timestamp(item["expires_at"])
                )
                for ref, item in (answer.get("records") or {}).items()
            }
            unreadable = builtins.list(answer.get("errors") or {})
            if unreadable:
                # The resolve answer holds no record for these refs.
                rows = self._json("POST", "/batch-get", token, body={"refs": unreadable})
                for ref, record in (rows.get("records") or {}).items():
                    resolved[ref] = _Resolved(record=record, credentials=None, expires_at=None)
            if self._cache_resolved:
                for ref, item in resolved.items():
                    self._cache.put(team_id, ref, item, generation)
            found.update(resolved)
        return found

    @staticmethod
    def _secrets(resolved: _Resolved) -> Mapping[str, Any]:
        return _UnreadableSecrets() if resolved.credentials is None else dict(resolved.credentials)

    def _claimed_kinds(self, scope: RowScope) -> builtins.list[str] | None:
        return _scope_kinds(scope) if self._claim_scope_kinds else None

    def _with_secrets(
        self, rows: Iterable[Mapping[str, Any]], scope: RowScope, *, team_ids: Collection[int] | None = None
    ) -> builtins.list[IntegrationRecord]:
        """The records of the rows, with their secrets. `team_ids` names the teams that the read asked for."""
        rows = builtins.list(rows)
        if not self._return_secrets:
            return [_to_record(row, _WithheldSecrets()) for row in rows]
        refs_by_team: dict[int, builtins.list[str]] = {}
        for row in rows:
            row_team_id = int(row["team_id"])
            # The token of the next request names the team of the row, so a row of a team that the read
            # did not ask for must not reach it.
            if team_ids is not None and row_team_id not in team_ids:
                raise IntegrationServiceError("validation", "The service returned a row of another team")
            refs_by_team.setdefault(row_team_id, []).append(str(row["reference"]))
        kinds = self._claimed_kinds(scope)
        resolved = {
            (team_id, ref): item
            for team_id, refs in refs_by_team.items()
            for ref, item in self._resolve("resolve", team_id, refs, kinds=kinds).items()
        }
        # A cached resolve older than the listed row holds old secrets. Read those rows again, and build
        # each record from the resolve answer, so its metadata and secrets come from one version.
        stale_by_team: dict[int, builtins.list[str]] = {}
        for row in rows:
            key = (int(row["team_id"]), str(row["reference"]))
            if key in resolved and resolved[key].record.get("version") != row.get("version"):
                stale_by_team.setdefault(key[0], []).append(key[1])
        for team_id, refs in stale_by_team.items():
            fresh = self._resolve("resolve", team_id, refs, use_cache=False, kinds=kinds)
            for ref in refs:
                resolved.pop((team_id, ref), None)
            resolved.update({(team_id, ref): item for ref, item in fresh.items()})
        records: builtins.list[IntegrationRecord] = []
        for row in rows:
            item = resolved.get((int(row["team_id"]), str(row["reference"])))
            # A row that another process deleted after the list.
            if item is not None:
                records.append(_to_record(item.record, self._secrets(item)))
        return records

    # Reads

    def _list_pages(
        self,
        operation: str,
        team_id: int,
        scope: RowScope,
        group: _KindGroup,
        row_filter: RowFilter,
        *,
        newest_first: bool,
        limit: int | None,
        budget: RowBudget | None = None,
    ) -> Iterator[Mapping[str, Any]]:
        params: dict[str, Any] = {
            "source_rows": scope.source_rows.value,
            "newest_first": "true" if newest_first else "false",
        }
        if group.kinds is not None:
            params["kind"] = group.kinds
        if group.auth_types is not None:
            params["auth_type"] = group.auth_types
        if row_filter.external_id is not None:
            params["external_id"] = row_filter.external_id
        for key, value in row_filter.where.items():
            # The service reads each value as JSON, so the comparison keeps the JSON type.
            params[f"where.{key}"] = json.dumps(value)
        returned = 0
        while True:
            remaining_limit = None if limit is None else limit - returned
            if remaining_limit is not None and remaining_limit <= 0:
                return
            params["limit"] = _page_size(budget, remaining_limit)
            page = self._json("GET", "", self._token(operation, team_id=team_id, kinds=group.kinds), params=params)
            results = page["results"]
            _accept_page(
                results,
                budget,
                team_ids=(team_id,),
                kinds=group.kinds,
                auth_types=group.auth_types,
                source_rows=scope.source_rows,
            )
            for row in results:
                yield row
                returned += 1
                if limit is not None and returned >= limit:
                    return
            if not page.get("next"):
                return
            params["after"] = page["next"]

    def _across_teams_pages(
        self, scope: RowScope, body: Mapping[str, Any], *, budget: RowBudget | None = None
    ) -> Iterator[Mapping[str, Any]]:
        """Every row of every team that matches `body`, for each (kinds, auth types) group of the scope."""
        selected_teams = self._selected_teams(body.get("team_ids"))
        excluded_teams = frozenset(body.get("exclude_team_ids") or ())
        allowed_teams = None if selected_teams is None else frozenset(selected_teams)
        for group in _kind_groups(scope):
            if group.kinds is None:
                raise IntegrationServiceError("validation", "A read across teams needs an accessor with a kind")
            page_body: dict[str, Any] = {
                **body,
                "team_ids": selected_teams,
                "kinds": group.kinds,
                "auth_types": group.auth_types,
                "source_rows": scope.source_rows.value,
            }
            while True:
                page_body["limit"] = _page_size(budget)
                token = self._token("list_across_teams", team_id=None, kinds=group.kinds)
                page = self._json("POST", "/list-across-teams", token, body=page_body)
                results = page["results"]
                _accept_page(
                    results,
                    budget,
                    team_ids=allowed_teams,
                    excluded_team_ids=excluded_teams,
                    kinds=group.kinds,
                    auth_types=group.auth_types,
                    source_rows=scope.source_rows,
                )
                yield from results
                if not page.get("next"):
                    break
                page_body["after"] = page["next"]

    @staticmethod
    def _external_id_path(kind: str, external_id: str) -> str:
        return f"/by-external-id/{quote(kind, safe='')}/{quote(external_id, safe='')}"

    def _by_external_id_pages(
        self, scope: RowScope, external_id: str, *, budget: RowBudget | None = None
    ) -> Iterator[Mapping[str, Any]]:
        """The rows of every team with this external id that are in the scope. Web only."""
        if scope.kinds is None:
            raise IntegrationServiceError("validation", "A read by external id needs an accessor with a kind")
        kinds = sorted({kind.kind for kind in scope.kinds})
        team_ids = self._selected_teams(None)
        allowed_teams = None if team_ids is None else frozenset(team_ids)
        for kind in kinds:
            params: dict[str, Any] = {"source_rows": scope.source_rows.value}
            if team_ids is not None:
                params["team_id"] = team_ids
            while True:
                params["limit"] = _page_size(budget)
                token = self._token("read_by_external_id", team_id=None, kinds=[kind])
                page = self._json("GET", self._external_id_path(kind, external_id), token, params=params)
                results = page["results"]
                _accept_page(
                    results,
                    budget,
                    team_ids=allowed_teams,
                    kinds=(kind,),
                    auth_types=None,
                    source_rows=scope.source_rows,
                )
                # The route has no auth type filter, so the row limit counts every row before filtering.
                yield from (row for row in results if _in_scope(scope, row))
                if not page.get("next"):
                    break
                params["after"] = page["next"]

    def _select(
        self,
        operation: str,
        scope: RowScope,
        row_filter: RowFilter,
        *,
        newest_first: bool = False,
        limit: int | None = None,
        budget: RowBudget | None = None,
    ) -> builtins.list[Mapping[str, Any]]:
        """The rows that match, ordered by `created_at` and then id, with no secrets."""

        def matching() -> Iterator[Mapping[str, Any]]:
            if row_filter.team_id is None and row_filter.team_ids is None:
                if row_filter.external_id is not None and not row_filter.where:
                    yield from self._by_external_id_pages(scope, row_filter.external_id, budget=budget)
                else:
                    body = {"external_id": row_filter.external_id, "where": dict(row_filter.where)}
                    yield from self._across_teams_pages(scope, body, budget=budget)
                return
            team_ids = [row_filter.team_id] if row_filter.team_id is not None else row_filter.team_ids or ()
            for team_id in dict.fromkeys(team_ids):
                for group in _kind_groups(scope):
                    yield from self._list_pages(
                        operation,
                        team_id,
                        scope,
                        group,
                        row_filter,
                        newest_first=newest_first,
                        limit=limit,
                        budget=budget,
                    )

        rows = builtins.list(matching())
        rows.sort(key=_sort_key, reverse=newest_first)
        return rows if limit is None else rows[:limit]

    def get(self, scope: RowScope, *, team_id: int, id: int) -> IntegrationRecord:
        legacy_id = _lookup_id(id)
        resolved = (
            None
            if legacy_id is None
            else self._resolve("get", team_id, [str(legacy_id)], kinds=self._claimed_kinds(scope)).get(str(legacy_id))
        )
        if resolved is None or not _in_scope(scope, resolved.record):
            raise IntegrationNotFound(f"No integration {id!r} in {scope!r} for team {team_id}")
        return _to_record(resolved.record, self._secrets(resolved))

    def get_many(self, scope: RowScope, *, team_id: int, ids: Sequence[int]) -> dict[int, IntegrationRecord]:
        # Like Django, an id that `int()` cannot convert raises.
        refs = [str(legacy_id) for legacy_id in (int(id) for id in ids) if legacy_id >= 0]
        records = (
            _to_record(item.record, self._secrets(item))
            for item in self._resolve("get_many", team_id, refs, kinds=self._claimed_kinds(scope)).values()
            if _in_scope(scope, item.record)
        )
        return {record.id: record for record in records}

    def find(self, scope: RowScope, row_filter: RowFilter) -> IntegrationRecord | None:
        records = self._with_secrets(
            self._select("find", scope, row_filter, limit=1, budget=self._budget()),
            scope,
            team_ids=_filter_teams(row_filter),
        )
        return records[0] if records else None

    def list(
        self, scope: RowScope, row_filter: RowFilter, *, newest_first: bool = False
    ) -> builtins.list[IntegrationRecord]:
        limit = None if self._max_rows is None else self._max_rows + 1
        rows = self._select(
            "list",
            scope,
            row_filter,
            newest_first=newest_first,
            limit=limit,
            budget=self._budget(max_rows=self._max_rows),
        )
        if self._max_rows is not None and len(rows) > self._max_rows:
            raise ServiceRowLimitExceeded(self._max_rows)
        return self._with_secrets(rows, scope, team_ids=_filter_teams(row_filter))

    def exists(self, scope: RowScope, row_filter: RowFilter) -> bool:
        return bool(self._select("exists", scope, row_filter, limit=1, budget=self._budget()))

    def count(self, scope: RowScope, row_filter: RowFilter) -> int:
        return len(self._select("count", scope, row_filter, budget=self._budget()))

    def get_by_external_id(self, scope: RowScope, *, external_id: str, id: int) -> IntegrationRecord:
        legacy_id = _lookup_id(id)
        rows = (
            []
            if legacy_id is None
            else [
                row
                for row in self._by_external_id_pages(scope, external_id, budget=self._budget())
                if row.get("legacy_id") == legacy_id
            ]
        )
        records = self._with_secrets(rows, scope)
        if not records:
            raise IntegrationNotFound(f"No integration {id!r} with external id {external_id!r} in {scope!r}")
        return records[0]

    def list_across_teams(
        self, scope: RowScope, cross_team_filter: CrossTeamFilter
    ) -> builtins.list[IntegrationRecord]:
        f = cross_team_filter
        body = {
            "team_ids": None if f.team_ids is None else builtins.list(f.team_ids),
            "exclude_team_ids": builtins.list(f.exclude_team_ids),
            "created_by_ids": None if f.created_by_ids is None else builtins.list(f.created_by_ids),
            "external_id": f.external_id,
            "where": dict(f.where),
            "where_in": {key: builtins.list(values) for key, values in f.where_in.items()},
            "where_iexact": dict(f.where_iexact),
            "has_config_key": f.has_config_key,
        }
        # The service pages by `created_at`, but the SDK orders by id and pages with `after_id`. So
        # the backend reads every page and orders the rows itself.
        rows = [
            _to_record(row, _WithheldSecrets()) for row in self._across_teams_pages(scope, body, budget=self._budget())
        ]
        rows.sort(key=lambda record: record.id, reverse=f.newest_first)
        if f.after_id is not None:
            rows = [row for row in rows if (row.id < f.after_id if f.newest_first else row.id > f.after_id)]
        return builtins.list(rows if f.limit is None else rows[: f.limit])

    # Writes

    @staticmethod
    def _new_body(new: NewIntegration) -> dict[str, Any]:
        return {
            "kind": new.kind,
            "integration_id": new.external_id,
            "auth_type": effective_auth_type(new.kind, new.config),
            "config": dict(new.config),
            "sensitive_config": dict(new.sensitive_config),
            "created_by_id": new.created_by_id,
            "is_source_row": SOURCE_MARKER_CONFIG_KEY in new.config,
        }

    @staticmethod
    def _patch_body(patch: IntegrationPatch) -> dict[str, Any]:
        return {
            "config_patch": dict(patch.config_patch),
            "config_remove": builtins.list(patch.config_remove),
            "sensitive_config_patch": dict(patch.sensitive_config_patch),
            "sensitive_config_remove": builtins.list(patch.sensitive_config_remove),
            "errors": patch.errors,
        }

    def create(self, new: NewIntegration) -> IntegrationRecord:
        token = self._token("create", team_id=new.team_id, kinds=[new.kind], user_id=new.created_by_id)
        # The same key on the retry, so a create that reached the service before the connection dropped
        # returns the same row and does not raise a conflict.
        headers = {"Idempotency-Key": str(uuid.uuid4())}
        row = self._json("POST", "", token, body=self._new_body(new), headers=headers)
        self._cache.invalidate(new.team_id, str(row["reference"]))
        return _to_record(row, dict(new.sensitive_config))

    def upsert(self, scope: RowScope, new: NewIntegration) -> tuple[IntegrationRecord, bool]:
        token = self._token("upsert", team_id=new.team_id, kinds=[new.kind], user_id=new.created_by_id)
        answer = self._json("PUT", "/upsert", token, body=self._new_body(new))
        row = answer["record"]
        self._cache.invalidate(new.team_id, str(row["reference"]))
        return _to_record(row, dict(new.sensitive_config)), bool(answer["created"])

    def _patch_row(self, scope: RowScope, team_id: int, id: int, body: Mapping[str, Any]) -> tuple[str, bool]:
        """Apply a patch body to one row of the scope. Returns the ref of the row and True when the row changed."""
        legacy_id = _lookup_id(id)
        if legacy_id is None:
            raise IntegrationNotFound(f"No integration {id!r} in {scope!r} for team {team_id}")
        ref = str(legacy_id)
        token = self._token("update", team_id=team_id, kinds=_scope_kinds(scope), refs=[ref])
        try:
            for attempt in range(1, WRITE_ATTEMPTS + 1):
                row = self._json("GET", f"/{ref}", token)
                if not _in_scope(scope, row):
                    raise IntegrationNotFound(f"No integration {id!r} in {scope!r} for team {team_id}")
                try:
                    patched = self._json(
                        "PATCH", f"/{ref}", token, body=body, headers={"If-Match": f'"{row["version"]}"'}
                    )
                except _VersionMismatch:
                    if attempt == WRITE_ATTEMPTS:
                        raise
                    continue
                return ref, patched["version"] != row["version"]
        finally:
            self._cache.invalidate(team_id, ref)
        raise AssertionError("unreachable")

    def update(self, scope: RowScope, *, team_id: int, id: int, patch: IntegrationPatch) -> IntegrationRecord:
        ref, _changed = self._patch_row(scope, team_id, id, self._patch_body(patch))
        resolved = self._resolve("resolve", team_id, [ref], use_cache=False).get(ref)
        if resolved is None:
            raise IntegrationNotFound(f"Integration {id!r} of team {team_id} was deleted after the update")
        return _to_record(resolved.record, self._secrets(resolved))

    def delete(self, scope: RowScope, *, team_id: int, id: int) -> None:
        legacy_id = _lookup_id(id)
        if legacy_id is None:
            raise IntegrationNotFound(f"No integration {id!r} in {scope!r} for team {team_id}")
        ref = str(legacy_id)
        token = self._token("delete", team_id=team_id, kinds=_scope_kinds(scope), refs=[ref])
        try:
            for attempt in range(1, WRITE_ATTEMPTS + 1):
                row = self._json("GET", f"/{ref}", token)
                if not _in_scope(scope, row):
                    raise IntegrationNotFound(f"No integration {id!r} in {scope!r} for team {team_id}")
                try:
                    self._request(
                        "DELETE",
                        f"/{ref}",
                        token,
                        headers={"If-Match": f'"{row["version"]}"'},
                        not_found_ok_on_retry=True,
                    )
                    return
                except _VersionMismatch:
                    if attempt == WRITE_ATTEMPTS:
                        raise
        finally:
            self._cache.invalidate(team_id, ref)

    def change_external_id(self, scope: RowScope, *, team_id: int, id: int, external_id: str) -> IntegrationRecord:
        raise _unsupported("change_external_id")

    def _rows_by_external_id(
        self, scope: RowScope, external_id: str
    ) -> dict[str, tuple[builtins.list[Mapping[str, Any]], bool]]:
        """For each kind, the rows of the scope with this external id, and True when they are all its rows.

        The routes by external id write every row of a kind and have no auth type filter. When the scope
        names only some auth types of a kind, the backend writes the rows of the scope one by one.
        """
        if scope.kinds is None:
            raise IntegrationServiceError("validation", "A write by external id needs an accessor with a kind")
        unscoped = RowScope(
            kinds=tuple(KindScope(kind=kind) for kind in sorted({k.kind for k in scope.kinds})),
            source_rows=scope.source_rows,
        )
        rows_by_kind: dict[str, builtins.list[Mapping[str, Any]]] = {}
        for row in self._by_external_id_pages(unscoped, external_id):
            rows_by_kind.setdefault(str(row["kind"]), []).append(row)
        return {
            kind: ([row for row in rows if _in_scope(scope, row)], all(_in_scope(scope, row) for row in rows))
            for kind, rows in rows_by_kind.items()
        }

    def update_by_external_id(self, scope: RowScope, *, external_id: str, patch: IntegrationPatch) -> int:
        body = self._patch_body(patch)
        changed = 0
        for kind, (rows, whole_kind) in self._rows_by_external_id(scope, external_id).items():
            try:
                if whole_kind:
                    token = self._token("update_by_external_id", team_id=None, kinds=[kind])
                    params = {"source_rows": scope.source_rows.value}
                    answer = self._json(
                        "PATCH", self._external_id_path(kind, external_id), token, params=params, body=body
                    )
                    changed += int(answer["updated"])
                else:
                    changed += sum(
                        self._patch_row(scope, int(row["team_id"]), row["legacy_id"], body)[1] for row in rows
                    )
            finally:
                for row in rows:
                    self._cache.invalidate(int(row["team_id"]), str(row["reference"]))
        return changed

    def delete_by_external_id(self, scope: RowScope, *, external_id: str) -> int:
        deleted = 0
        for kind, (rows, whole_kind) in self._rows_by_external_id(scope, external_id).items():
            try:
                if whole_kind:
                    token = self._token("delete_by_external_id", team_id=None, kinds=[kind])
                    params = {"source_rows": scope.source_rows.value}
                    # A repeat after a dropped connection deletes nothing and answers 0.
                    answer = self._json("DELETE", self._external_id_path(kind, external_id), token, params=params)
                    deleted += int(answer["deleted"])
                else:
                    for row in rows:
                        self.delete(scope, team_id=int(row["team_id"]), id=row["legacy_id"])
                        deleted += 1
            finally:
                for row in rows:
                    self._cache.invalidate(int(row["team_id"]), str(row["reference"]))
        return deleted

    def refresh_access_token(
        self, scope: RowScope, *, team_id: int, id: int, stale_access_token: str | None
    ) -> TokenRefresh:
        raise _unsupported("refresh_access_token")

    def count_by_external_ids(self, scope: RowScope, *, external_ids: Sequence[str]) -> dict[str, int]:
        raise _unsupported("count_by_external_ids")

    def update_where(self, scope: RowScope, row_filter: RowFilter, patch: IntegrationPatch) -> UpdatedRows:
        raise _unsupported("update_where")

    def get_repository_cache(self, scope: RowScope, *, team_id: int, id: int) -> RepositoryCache:
        raise _unsupported("get_repository_cache")

    def set_repository_cache(
        self,
        scope: RowScope,
        *,
        team_id: int,
        id: int,
        repositories: builtins.list[dict[str, object]] | None,
        updated_at: datetime,
    ) -> None:
        raise _unsupported("set_repository_cache")

    def expire_repository_cache_by_external_id(self, scope: RowScope, *, external_id: str) -> int:
        raise _unsupported("expire_repository_cache_by_external_id")
