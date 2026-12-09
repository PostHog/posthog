"""A small REST client for the Gigahog calls that the data import writer makes.

Gigahog is a hoglake server, so the routes and bodies are hoglake's (`server/.../api/Routes.kt` and `Dto.kt` in
PostHog/hoglake). pyhoglake is not used, because it needs a newer pyarrow than this repository pins.

The writer reaches Gigahog on its public listener, which refuses every request without a valid token. For each team,
the writer exchanges its `hlw_` credential at hogtower's OAuth token endpoint for two credentials that cover only that
team: a Gigahog token, and an S3 session that reads the team's prepared files and writes its Gigahog prefix.

This module must not import the workflow module: the workflow imports it.
"""

from __future__ import annotations

import os
import time
import uuid
import datetime as dt
import threading
from collections.abc import Callable, Mapping, Sequence
from dataclasses import field
from functools import partial
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlsplit

import requests
import structlog

from posthog.dataclasses import frozen
from posthog.security.outbound_proxy import internal_requests_session

LOGGER = structlog.get_logger(__name__)

_USER_AGENT = "posthog-data-imports-writer"
_REQUEST_TIMEOUT_SECONDS = 60.0
_TRANSIENT_ATTEMPTS = 4
_TRANSIENT_BACKOFF_SECONDS = 1.0
# A copy cannot renew its S3 session, so credentials are renewed while a copy started on them has this long to run.
_CREDENTIAL_RENEWAL_MARGIN_SECONDS = 300.0
_MAX_CACHED_TEAM_CREDENTIALS = 256

GRANT_TYPE_TOKEN_EXCHANGE = "urn:ietf:params:oauth:grant-type:token-exchange"
SUBJECT_TOKEN_TYPE_GIGAHOG_IMPORT_LEASE = "urn:posthog:params:oauth:token-type:gigahog-import-lease"
ACTOR_TOKEN_TYPE_JWT = "urn:ietf:params:oauth:token-type:jwt"


@frozen
class GigahogConfig:
    url: str
    catalog: str
    data_path: str
    token_url: str
    client_id: str | None = None
    client_secret: str | None = field(default=None, repr=False)
    actor_token_file: str | None = None
    lease_id: str | None = None
    api_direct: bool = False
    oauth_direct: bool = False


@frozen
class GigahogStorageSession:
    access_key_id: str
    secret_access_key: str = field(repr=False)
    session_token: str = field(repr=False)
    region: str | None


@frozen
class _TeamCredentials:
    access_token: str = field(repr=False)
    storage: GigahogStorageSession
    expires_at_monotonic: float
    renew_at_monotonic: float


@frozen
class GigahogColumn:
    name: str
    type: str
    type_params: Mapping[str, Any] | None = None
    nullable: bool = True

    def to_wire(self) -> dict[str, Any]:
        body: dict[str, Any] = {"name": self.name, "type": self.type, "nullable": self.nullable}
        if self.type_params:
            body["type_params"] = dict(self.type_params)
        return body


@frozen
class GigahogContainment:
    field: str
    value: int
    org: str | None


@frozen
class GigahogNamespace:
    name: str
    containment: GigahogContainment | None


@frozen
class GigahogTable:
    namespace: str
    name: str
    table_uuid: uuid.UUID
    read_snapshot_id: int
    columns: tuple[GigahogColumn, ...]


@frozen
class GigahogFile:
    path: str
    record_count: int
    file_size_bytes: int
    footer_size: int

    def to_wire(self) -> dict[str, Any]:
        return {
            "path": self.path,
            "record_count": self.record_count,
            "file_size_bytes": self.file_size_bytes,
            "footer_size": self.footer_size,
        }


@frozen
class GigahogCommit:
    snapshot_id: int
    ended_files: int | None


@frozen
class GigahogTableCreation:
    operation_id: uuid.UUID
    table_uuid: uuid.UUID
    write_path: str
    # prepared, committed, rejected or aborted. Only committed means the table is published.
    state: str
    reason: str | None
    snapshot_id: int | None


class GigahogError(Exception):
    def __init__(self, status_code: int, code: str, detail: str | None, *, after_ambiguous_send: bool = False) -> None:
        super().__init__(f"Gigahog answered HTTP {status_code} {code}" + (f": {detail}" if detail else ""))
        self.status_code = status_code
        self.code = code
        self.detail = detail
        # An earlier send of the same request ended without a clear answer, and it may have been applied.
        self.after_ambiguous_send = after_ambiguous_send

    @property
    def retryable(self) -> bool:
        # A fresh read fixes a 409 or 410, and hogtower's team sync fixes `invalid_target`. 429 and 5xx are the server's
        # own trouble. Every other 4xx refuses the request itself, so a repeat fails the same way.
        return self.status_code in (409, 410, 429) or self.status_code >= 500 or self.code == "invalid_target"

    @property
    def refused(self) -> bool:
        # A 5xx can come after the server applied the request, and a 429 can come from a proxy. Another 4xx is a
        # refusal, unless an earlier send may have landed: a repeat's auth refusal precedes the receipt lookup.
        return 400 <= self.status_code < 500 and self.status_code != 429 and not self.after_ambiguous_send


class GigahogTokenError(GigahogError):
    """hogtower refused or failed the token exchange, which says nothing about what Gigahog applied."""

    @property
    def is_lease_expired(self) -> bool:
        if self.code == "lease_expired":
            return True
        return (
            self.status_code == 400
            and self.code == "invalid_grant"
            and self.detail is not None
            and "expired" in self.detail.lower()
        )

    @property
    def retryable(self) -> bool:
        return self.is_lease_expired or super().retryable

    @property
    def refused(self) -> bool:
        return False


# Per process and per team, so a team's syncs reuse its credentials, and one team's slow exchange blocks no other.
_team_credentials: dict[tuple[str, str, int], _TeamCredentials] = {}
_team_locks: dict[tuple[str, str, int], threading.Lock] = {}
_team_locks_lock = threading.Lock()


def _credential_cache_key(config: GigahogConfig, team_id: int) -> tuple[str, str, int]:
    identity = f"lease:{config.lease_id}" if config.lease_id else str(config.client_id or "")
    return (config.token_url, identity, team_id)


def _prune_expired_credentials(now_monotonic: float) -> None:
    if len(_team_credentials) <= _MAX_CACHED_TEAM_CREDENTIALS:
        return
    expired = [k for k, v in _team_credentials.items() if now_monotonic >= v.expires_at_monotonic]
    for k in expired:
        _team_credentials.pop(k, None)
    if len(_team_credentials) > _MAX_CACHED_TEAM_CREDENTIALS:
        oldest = sorted(_team_credentials, key=lambda k: _team_credentials[k].expires_at_monotonic)
        for k in oldest[: len(_team_credentials) - _MAX_CACHED_TEAM_CREDENTIALS]:
            _team_credentials.pop(k, None)


def _read_actor_token(path: str) -> str:
    try:
        token = Path(path).read_text(encoding="utf-8").strip()
    except OSError as error:
        raise GigahogTokenError(
            0, "missing_actor_token", f"Unable to read actor_token_file '{path}': {error}"
        ) from error
    if not token:
        raise GigahogTokenError(0, "missing_actor_token", f"actor_token_file '{path}' is empty")
    return token


def _token_exchange_form(config: GigahogConfig, team_id: int) -> dict[str, str]:
    if config.lease_id:
        if not config.actor_token_file:
            raise GigahogTokenError(
                0, "missing_actor_token", "GIGAHOG_IMPORTS_ACTOR_TOKEN_FILE is required for lease token exchange"
            )
        return {
            "grant_type": GRANT_TYPE_TOKEN_EXCHANGE,
            "subject_token": config.lease_id,
            "subject_token_type": SUBJECT_TOKEN_TYPE_GIGAHOG_IMPORT_LEASE,
            "actor_token": _read_actor_token(config.actor_token_file),
            "actor_token_type": ACTOR_TOKEN_TYPE_JWT,
        }
    if not (config.client_id and config.client_secret):
        raise GigahogTokenError(
            0,
            "missing_client_credentials",
            "Either lease credentials or hlw_ client credentials are required for Gigahog token exchange",
        )
    return {
        "grant_type": "client_credentials",
        "client_id": config.client_id,
        "client_secret": config.client_secret,
        "team_id": str(team_id),
    }


def _team_credentials_for(
    config: GigahogConfig, team_id: int, session: requests.Session, *, renew: bool = False
) -> _TeamCredentials:
    key = _credential_cache_key(config, team_id)
    with _team_locks_lock:
        team_lock = _team_locks.setdefault(key, threading.Lock())
    with team_lock:
        now_monotonic = time.monotonic()
        cached = _team_credentials.get(key)
        if renew or cached is None or now_monotonic >= cached.renew_at_monotonic:
            cached = _exchange_for_team(config, team_id, session)
            _team_credentials[key] = cached
            _prune_expired_credentials(now_monotonic)
        return cached


def _exchange_for_team(config: GigahogConfig, team_id: int, session: requests.Session) -> _TeamCredentials:
    form_data = _token_exchange_form(config, team_id)
    response, _ = _send_repeating_transient_failures(
        partial(
            session.post,
            config.token_url,
            data=form_data,
            headers={"User-Agent": _USER_AGENT},
            timeout=_REQUEST_TIMEOUT_SECONDS,
            allow_redirects=not config.oauth_direct,
        ),
        target="token",
    )
    if response.status_code >= 300:
        raise _error_from_response(response, error_type=GigahogTokenError)
    body = response.json()
    storage = body["storage"]
    storage_expires_at = dt.datetime.fromisoformat(storage["expiration"])
    if storage_expires_at.tzinfo is None:
        storage_expires_at = storage_expires_at.replace(tzinfo=dt.UTC)
    lifetime = min(
        float(body["expires_in"]),
        (storage_expires_at - dt.datetime.now(dt.UTC)).total_seconds(),
    )
    now_monotonic = time.monotonic()
    return _TeamCredentials(
        access_token=body["access_token"],
        storage=GigahogStorageSession(
            access_key_id=storage["access_key_id"],
            secret_access_key=storage["secret_access_key"],
            session_token=storage["session_token"],
            region=storage.get("region"),
        ),
        expires_at_monotonic=now_monotonic + max(lifetime, 0),
        renew_at_monotonic=now_monotonic + max(lifetime - _CREDENTIAL_RENEWAL_MARGIN_SECONDS, 0),
    )


class GigahogClient:
    """Gigahog calls for one team, with that team's token."""

    def __init__(self, config: GigahogConfig, *, team_id: int, session: requests.Session | None = None) -> None:
        if config.oauth_direct:
            try:
                token_url = urlsplit(config.token_url)
                port = token_url.port
                valid = token_url.scheme == "https" and bool(token_url.hostname) and port != 0
            except ValueError:
                valid = False
            if not valid:
                raise GigahogTokenError(0, "invalid_token_url", "Direct OAuth requires a valid HTTPS URL")
        self._config = config
        self._team_id = team_id
        self._session = session or requests.Session()
        self._api_session = internal_requests_session() if config.api_direct else self._session
        self._oauth_session = internal_requests_session() if config.oauth_direct else self._session
        if config.oauth_direct:
            self._oauth_session.verify = os.getenv("REQUESTS_CA_BUNDLE") or os.getenv("CURL_CA_BUNDLE") or True
        self._base = f"{config.url.rstrip('/')}/v1/catalogs/{_segment(config.catalog)}"

    def close(self) -> None:
        if self._api_session is not self._session:
            self._api_session.close()
        if self._oauth_session is not self._session:
            self._oauth_session.close()
        self._session.close()

    def __enter__(self) -> GigahogClient:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def storage_session(self, *, fresh: bool = False) -> GigahogStorageSession:
        """The team's S3 session. A `fresh` one has its full lifetime, for a copy that may take long."""
        return _team_credentials_for(self._config, self._team_id, self._oauth_session, renew=fresh).storage

    def namespace(self, namespace: str) -> GigahogNamespace:
        body = self._request("GET", f"/namespaces/{_segment(namespace)}")
        containment = body.get("containment")
        return GigahogNamespace(
            name=body["name"],
            containment=None
            if containment is None
            else GigahogContainment(
                field=containment["field"], value=int(containment["value"]), org=containment.get("org")
            ),
        )

    def table(self, namespace: str, table: str) -> GigahogTable | None:
        try:
            body = self._request("GET", f"/namespaces/{_segment(namespace)}/tables/{_segment(table)}")
        except GigahogError as error:
            if error.status_code == 404:
                return None
            raise
        return _table_from_wire(body)

    def create_table(self, namespace: str, table: str, columns: Sequence[GigahogColumn]) -> GigahogTable:
        """Create the table, or return the existing one when a concurrent writer created it first."""
        try:
            self._request(
                "POST",
                f"/namespaces/{_segment(namespace)}/tables",
                json={"name": table, "columns": [column.to_wire() for column in columns], "message": "data imports"},
            )
        except GigahogError as error:
            if error.code != "already_exists":
                raise
        created = self.table(namespace, table)
        if created is None:
            raise GigahogError(404, "table_not_found", f"{namespace}.{table} is missing right after its creation")
        return created

    def replace_table_files(
        self,
        table: GigahogTable,
        files: Sequence[GigahogFile],
        *,
        idempotency_key: uuid.UUID,
        message: str,
    ) -> GigahogCommit:
        """End every live file of the table and add `files`, in one snapshot based on `table.read_snapshot_id`.

        The server keeps a receipt per idempotency key, so the identical body sent again after a lost response
        returns the first commit. A changed body under the same key is refused, so a caller that reads the table
        again must also use a new key.
        """
        guard = {"namespace": table.namespace, "table": table.name, "expected_table_uuid": str(table.table_uuid)}
        body = self._request(
            "POST",
            "/commit/replacements/prepared",
            json={
                "read_snapshot": table.read_snapshot_id,
                "idempotency_key": str(idempotency_key),
                "appends": [{**guard, "files": [file.to_wire() for file in files]}],
                "file_ends": [{**guard, "all_files": True}],
                "message": message,
            },
        )
        return GigahogCommit(snapshot_id=int(body["snapshot_id"]), ended_files=body.get("ended_files"))

    def prepare_table_replacement(
        self,
        table: GigahogTable,
        columns: Sequence[GigahogColumn],
        *,
        operation_id: uuid.UUID,
        message: str,
    ) -> GigahogTableCreation:
        """Prepare a new definition of the table that replaces it when published, based on `table.read_snapshot_id`.

        The same operation id with the same definition returns the same operation. The files of the new table go
        below the `write_path` of the answer.
        """
        body = self._request(
            "PUT",
            f"/table-creations/{operation_id}",
            json={
                "namespace": table.namespace,
                "name": table.name,
                "columns": [column.to_wire() for column in columns],
                "replacement": {"expected_table_uuid": str(table.table_uuid), "read_snapshot": table.read_snapshot_id},
                "message": message,
            },
        )
        return _table_creation_from_wire(body)

    def publish_table_creation(self, operation_id: uuid.UUID, files: Sequence[GigahogFile]) -> GigahogTableCreation:
        """Publish the prepared definition and `files` in one snapshot. Only a `committed` state is a success.

        The identical ordered file list sent again returns the first receipt.
        """
        body = self._request(
            "POST", f"/table-creations/{operation_id}/commit", json={"files": [file.to_wire() for file in files]}
        )
        return _table_creation_from_wire(body)

    def abort_table_creation(self, operation_id: uuid.UUID) -> GigahogTableCreation:
        """Fence the operation so it can no longer publish. A `committed` state means publication won the race."""
        return _table_creation_from_wire(self._request("POST", f"/table-creations/{operation_id}/abort"))

    def _request(self, method: str, path: str, *, json: Any = None) -> Any:
        """Send the request, repeating it on a lost connection, a 5xx or a 429, and renewing the token on a 401.

        Every call this client makes is safe to repeat with the same body: a create answers `already_exists` when
        the first attempt went through, a commit carries an idempotency key, and a table creation operation is
        idempotent per operation id. The author is left out, so the
        server records the token's subject, which is the only author it accepts from a tenant token.
        """
        renewed = False
        ambiguous = False
        while True:
            token = _team_credentials_for(self._config, self._team_id, self._oauth_session, renew=renewed).access_token
            response, ambiguous_send = _send_repeating_transient_failures(
                partial(
                    self._api_session.request,
                    method,
                    f"{self._base}{path}",
                    json=json,
                    headers={"User-Agent": _USER_AGENT, "Authorization": f"Bearer {token}"},
                    timeout=_REQUEST_TIMEOUT_SECONDS,
                    allow_redirects=not self._config.api_direct,
                ),
                target=path,
            )
            ambiguous = ambiguous or ambiguous_send
            if response.status_code < 300:
                return response.json() if response.content else None
            refusal = _error_from_response(response, after_ambiguous_send=ambiguous)
            if refusal.status_code != 401 or renewed:
                raise refusal
            LOGGER.warning("Renewing the Gigahog token after a 401", path=path)
            renewed = True


def _send_repeating_transient_failures(
    send: Callable[[], requests.Response], *, target: str
) -> tuple[requests.Response, bool]:
    """Send, and repeat on a lost connection, a 5xx or a 429.

    Return the last response, whatever its status, and whether an earlier send ended without a clear answer.
    """
    for attempt in range(1, _TRANSIENT_ATTEMPTS + 1):
        try:
            response = send()
        except requests.RequestException as transport_error:
            if attempt == _TRANSIENT_ATTEMPTS:
                raise
            LOGGER.warning(
                "Repeating a Gigahog request after a transport error", target=target, error=str(transport_error)
            )
        else:
            transient = response.status_code == 429 or response.status_code >= 500
            if not transient or attempt == _TRANSIENT_ATTEMPTS:
                return response, attempt > 1
            LOGGER.warning("Repeating a Gigahog request", target=target, status=response.status_code)
        time.sleep(_TRANSIENT_BACKOFF_SECONDS * 2 ** (attempt - 1))
    raise AssertionError("unreachable")


def _segment(name: str) -> str:
    return quote(name, safe="")


def _error_from_response(
    response: requests.Response,
    *,
    error_type: type[GigahogError] = GigahogError,
    after_ambiguous_send: bool = False,
) -> GigahogError:
    code = f"http_{response.status_code}"
    detail: str | None = None
    try:
        body = response.json()
    except ValueError:
        detail = response.text[:500] or None
    else:
        if isinstance(body, dict):
            code = str(body.get("error") or code)
            detail = body.get("detail") or body.get("error_description")
    return error_type(response.status_code, code, detail, after_ambiguous_send=after_ambiguous_send)


def _table_creation_from_wire(body: Mapping[str, Any]) -> GigahogTableCreation:
    snapshot_id = body.get("snapshot_id")
    return GigahogTableCreation(
        operation_id=uuid.UUID(body["operation_id"]),
        table_uuid=uuid.UUID(body["table_uuid"]),
        write_path=body["write_path"],
        state=body["state"],
        reason=body.get("reason"),
        snapshot_id=None if snapshot_id is None else int(snapshot_id),
    )


def _table_from_wire(body: Mapping[str, Any]) -> GigahogTable:
    return GigahogTable(
        namespace=body["namespace"],
        name=body["name"],
        table_uuid=uuid.UUID(body["table_uuid"]),
        read_snapshot_id=int(body["read_snapshot_id"]),
        columns=tuple(
            GigahogColumn(
                name=column["name"],
                type=column["type"],
                type_params=column.get("type_params"),
                nullable=column.get("nullable", True),
            )
            for column in body["columns"]
        ),
    )
