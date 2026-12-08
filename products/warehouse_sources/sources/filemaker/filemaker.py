"""FileMaker Server OData v4 client.

FileMaker quirks this client handles, each checked against a live server:

- Query options need a literal `$`. FileMaker ignores `%24top` and returns its default page.
- A space in a query must be `%20`. FileMaker rejects `+` with a syntax error, so the query
  string is built here and never by `requests`.
- The `@nextLink` and `@context` URLs the server returns drop the OttoFMS `/otto` prefix, so
  pages are walked with a keyset on `ROWID` and the server's links are never followed.
- `ROWID` and `ROWMODID` are only returned with the `fmodata.include-specialcolumns`
  preference, and are absent from `$metadata`.
"""

import base64
import datetime
import threading
import dataclasses
from collections.abc import Callable, Iterator
from typing import Any, Optional
from urllib.parse import quote, urlparse

import requests
from requests import PreparedRequest, Response
from structlog.types import FilteringBoundLogger

from products.warehouse_sources.sources.filemaker.settings import (
    CONNECT_TIMEOUT_SECONDS,
    CONTAINER_EDM_TYPES,
    EDM_TYPE_LABELS,
    MAX_DISCOVERED_COLUMNS,
    MAX_RESPONSE_BYTES,
    ODATA_PATH,
    OTTO_ODATA_PATH,
    PAGE_SIZE,
    READ_DEADLINE_SECONDS,
    READ_TIMEOUT_SECONDS,
    REQUEST_TIMEOUT_SECONDS,
    RESPONSE_READ_CHUNK_BYTES,
    ROWID,
    ROWMODID,
)
from products.warehouse_sources.sources.sdk import (
    ExternalDataSchemaSyncType,
    IncrementalField,
    IncrementalFieldType,
    ResumableSourceManager,
    SourceInputs,
    SourceResponse,
    _NoRedirectSession,
    format_datetime,
    frozen,
    incremental_field,
    make_tracked_adapter,
    parse_datetime_value,
    rank_incremental_fields,
)

# Prefixes of the errors `FileMakerODataError` raises. `get_non_retryable_errors` matches on them.
AUTH_FAILED_ERROR = "FileMaker rejected the credentials (401)"
API_KEY_WRONG_DATABASE_ERROR = "The OttoFMS API key is not for this database"
DATABASE_NOT_OPEN_ERROR = "FileMaker could not open the database (802)"
TABLE_NOT_FOUND_ERROR = "FileMaker table not found (-1020)"
FIELD_NOT_FOUND_ERROR = "FileMaker field not found (8309)"
NON_JSON_RESPONSE_ERROR = "FileMaker returned a response that is not JSON"

_ODATA_ACCEPT = "application/json;odata.metadata=none"
_METADATA_ACCEPT = "application/json"
_SPECIAL_COLUMNS_PREFERENCE = "fmodata.include-specialcolumns"
# Characters left unescaped in query option values. Everything else, the space included, is
# percent-encoded, which is what FileMaker requires.
_QUERY_SAFE_CHARS = ",():'"


class FileMakerODataError(Exception):
    """A FileMaker OData request failed. The message names FileMaker's own error."""

    def __init__(self, message: str, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


@dataclasses.dataclass(frozen=True)
class FileMakerAuth:
    """Basic auth against FileMaker Server, or an OttoFMS API key sent through the OttoFMS proxy."""

    uses_otto: bool
    username: str | None = None
    password: str | None = dataclasses.field(default=None, repr=False)
    api_key: str | None = dataclasses.field(default=None, repr=False)

    def missing_credentials_error(self) -> str | None:
        if self.uses_otto:
            return None if self.api_key else "Enter the OttoFMS API key"
        if not self.username or not self.password:
            return "Enter the FileMaker username and password"
        return None

    def authorization_header(self) -> str:
        if self.uses_otto:
            return f"Bearer {self.api_key or ''}"
        token = base64.b64encode(f"{self.username or ''}:{self.password or ''}".encode()).decode()
        return f"Basic {token}"

    def secret_values(self) -> tuple[str, ...]:
        return tuple(value for value in (self.password, self.api_key) if value)


@frozen
class FileMakerResumeConfig:
    """Keyset position after the last page the pipeline received."""

    last_rowid: int
    last_incremental_value: Optional[str] = None


@dataclasses.dataclass(frozen=True)
class FileMakerColumn:
    name: str
    edm_type: str
    nullable: bool
    is_version_id: bool = False
    is_collection: bool = False

    @property
    def is_container(self) -> bool:
        return self.edm_type in CONTAINER_EDM_TYPES

    @property
    def type_label(self) -> str:
        label = EDM_TYPE_LABELS.get(self.edm_type, "text")
        return f"{label} (repeating)" if self.is_collection else label


@dataclasses.dataclass(frozen=True)
class FileMakerTable:
    name: str
    columns: tuple[FileMakerColumn, ...]
    key: tuple[str, ...]
    comment: str | None = None

    @property
    def syncable_columns(self) -> list[FileMakerColumn]:
        return [column for column in self.columns if not column.is_container]

    def column(self, name: str) -> FileMakerColumn | None:
        return next((column for column in self.columns if column.name == name), None)


def normalize_host(host: Optional[str]) -> str:
    """Normalize the server URL and reject anything but a bare https origin.

    The credentials travel in a header to a user-supplied host, so plaintext http:// is
    rejected. FileMaker Server only serves OData over https anyway.
    """
    value = (host or "").strip()
    if not value:
        raise ValueError("Invalid FileMaker Server URL: the URL is empty")
    if "://" not in value:
        value = f"https://{value}"
    value = value.rstrip("/")
    # A backslash or an encoded authority delimiter can make urlparse (which the host check
    # trusts) and the HTTP client disagree on the target host.
    lowered = value.lower()
    if "\\" in value or "%5c" in lowered or "%40" in lowered:
        raise ValueError(f"Invalid FileMaker Server URL: {value}")
    try:
        parsed = urlparse(value)
        port = parsed.port
    except ValueError:
        raise ValueError(f"Invalid FileMaker Server URL: {value}")
    if parsed.scheme != "https" or not parsed.hostname:
        raise ValueError(f"Invalid FileMaker Server URL (must be https): {value}")
    if parsed.path or parsed.query or parsed.fragment:
        raise ValueError(f"Invalid FileMaker Server URL (enter only the server address, without a path): {value}")
    # Credentials in the authority (user:pass@host) would send the request to `host` while the
    # host check could look elsewhere. The authority must be exactly host[:port].
    host_part = f"[{parsed.hostname}]" if ":" in parsed.hostname else parsed.hostname
    expected_netloc = host_part + (f":{port}" if port else "")
    if parsed.netloc.lower() != expected_netloc.lower():
        raise ValueError(f"Invalid FileMaker Server URL: {value}")
    return value


def hostname_of(host: Optional[str]) -> str:
    return urlparse(normalize_host(host)).hostname or ""


def database_root(host: Optional[str], auth: FileMakerAuth, database: str) -> str:
    name = database.strip()
    if not name:
        raise ValueError("Enter the name of the FileMaker database")
    path = OTTO_ODATA_PATH if auth.uses_otto else ODATA_PATH
    return f"{normalize_host(host)}{path}/{quote(name, safe='')}"


def quote_identifier(name: str) -> str:
    """Quote a field name for `$select`, `$filter` and `$orderby`, so spaces and symbols work."""
    return '"' + name.replace('"', '""') + '"'


def build_query(options: list[tuple[str, str]]) -> str:
    return "&".join(f"${name}={quote(value, safe=_QUERY_SAFE_CHARS)}" for name, value in options)


class _BoundedSession(_NoRedirectSession):
    """No-redirect session that bounds each request on time and response size.

    The server URL is user-supplied. A hostile host could stall a response, or return a huge or
    highly compressed body that `requests` would buffer whole. Pin a connect/read timeout and
    stream the body under a byte cap and a wall-clock deadline.
    """

    def send(self, request: PreparedRequest, **kwargs: Any) -> Response:
        if kwargs.get("timeout") is None:
            kwargs["timeout"] = (CONNECT_TIMEOUT_SECONDS, READ_TIMEOUT_SECONDS)
        kwargs["stream"] = True
        response = super().send(request, **kwargs)
        try:
            body = _read_capped(response)
        finally:
            response.close()
        response._content = body
        response._content_consumed = True  # type: ignore[attr-defined]
        return response

    def get_redirect_target(self, resp: Response) -> None:
        # With redirects off, `requests` still prepares the next hop for any 3xx with a Location,
        # and reads the whole body into memory to do it, before `_read_capped` can bound it.
        return None


def _read_capped(response: Response) -> bytes:
    result: dict[str, Any] = {}

    def drain() -> None:
        try:
            result["body"] = _stream_under_cap(response)
        except BaseException as exc:  # noqa: BLE001 — raised to the caller after the join below
            result["error"] = exc

    thread = threading.Thread(target=drain, daemon=True)
    thread.start()
    thread.join(READ_DEADLINE_SECONDS)
    if thread.is_alive():
        # Closing the response unblocks the raw read, so the abandoned thread can exit.
        response.close()
        raise ValueError(f"FileMaker response body was not fully delivered within {READ_DEADLINE_SECONDS}s")
    if "error" in result:
        raise result["error"]
    return result.get("body", b"")


def _stream_under_cap(response: Response) -> bytes:
    # Decode chunk by chunk, so a compressed body is bounded by the cap and not inflated whole.
    chunks: list[bytes] = []
    decoded = 0
    for chunk in response.raw.stream(RESPONSE_READ_CHUNK_BYTES, decode_content=True):
        decoded += len(chunk)
        if decoded > MAX_RESPONSE_BYTES:
            raise ValueError(f"FileMaker response body exceeded the {MAX_RESPONSE_BYTES}-byte limit")
        chunks.append(chunk)
    return b"".join(chunks)


def make_session(auth: FileMakerAuth) -> requests.Session:
    session = _BoundedSession()
    adapter = make_tracked_adapter(redact_values=auth.secret_values())
    session.mount("https://", adapter)
    session.headers.update(
        {
            "Authorization": auth.authorization_header(),
            "Accept": _ODATA_ACCEPT,
            "Prefer": _SPECIAL_COLUMNS_PREFERENCE,
        }
    )
    return session


def _error_from_response(response: Response) -> FileMakerODataError:
    """Turn a failed response into an error that names FileMaker's code and message."""
    code: str | None = None
    message = response.text[:500]
    try:
        body = response.json()
    except ValueError:
        body = None
    if isinstance(body, dict):
        error = body.get("error")
        if isinstance(error, dict):
            code = str(error.get("code")) if error.get("code") is not None else None
            message = str(error.get("message") or message)
        elif isinstance(error, str):
            # OttoFMS answers its own auth failures with {"error": "<message>"}.
            message = error

    status = response.status_code
    if status == 401 and "not for the given database" in message:
        return FileMakerODataError(f"{API_KEY_WRONG_DATABASE_ERROR}: {message}", status)
    # FileMaker answers a bad password on the service-level `$metadata` with error 9 ("Access
    # denied") and status 501, not 401.
    if status == 401 or code == "9":
        return FileMakerODataError(f"{AUTH_FAILED_ERROR}: {message}", status)
    if code == "802":
        return FileMakerODataError(f"{DATABASE_NOT_OPEN_ERROR}: {message}", status)
    if code == "-1020":
        return FileMakerODataError(f"{TABLE_NOT_FOUND_ERROR}: {message}", status)
    if code == "8309":
        return FileMakerODataError(f"{FIELD_NOT_FOUND_ERROR}: {message}", status)
    code_part = f", code {code}" if code else ""
    return FileMakerODataError(f"FileMaker OData request failed ({status}{code_part}): {message}", status)


def _get_json(session: requests.Session, url: str, headers: dict[str, str] | None = None) -> Any:
    response = session.get(url, headers=headers, timeout=REQUEST_TIMEOUT_SECONDS)
    if not response.ok:
        raise _error_from_response(response)
    try:
        return response.json()
    except ValueError:
        raise FileMakerODataError(
            f"{NON_JSON_RESPONSE_ERROR} (status {response.status_code}). Check that the server URL points at FileMaker Server.",
            response.status_code,
        )


def _entity_sets(namespace: dict[str, Any]) -> dict[str, str]:
    """Map each entity set to its entity type reference.

    FileMaker lists entity sets in the schema itself. Read an EntityContainer too, as the OData
    JSON format allows it.
    """
    entity_sets: dict[str, str] = {}
    for key, value in namespace.items():
        if not isinstance(value, dict):
            continue
        if value.get("$Kind") == "EntitySet":
            entity_sets[key] = str(value.get("$Type", ""))
        elif value.get("$Kind") == "EntityContainer":
            entity_sets.update(
                (name, str(member["$Type"]))
                for name, member in value.items()
                if isinstance(member, dict) and member.get("$Kind", "EntitySet") == "EntitySet" and "$Type" in member
            )
    return entity_sets


def _columns(entity_type: dict[str, Any]) -> tuple[FileMakerColumn, ...]:
    return tuple(
        FileMakerColumn(
            name=name,
            edm_type=str(definition.get("$Type", "Edm.String")),
            nullable=bool(definition.get("$Nullable", False)),
            is_version_id=definition.get("@VersionID") is True,
            is_collection=definition.get("$Collection") is True,
        )
        for name, definition in entity_type.items()
        if not name.startswith(("$", "@"))
        and isinstance(definition, dict)
        and definition.get("$Kind") != "NavigationProperty"
    )


def parse_metadata(document: Any) -> dict[str, FileMakerTable]:
    """Read the tables of one database from its JSON `$metadata` document."""
    if not isinstance(document, dict):
        raise FileMakerODataError(f"{NON_JSON_RESPONSE_ERROR}: $metadata is not an object")

    namespaces = [
        (key, value) for key, value in document.items() if not key.startswith(("$", "@")) and isinstance(value, dict)
    ]
    if not namespaces:
        return {}
    namespace_name, namespace = namespaces[0]

    tables: dict[str, FileMakerTable] = {}
    # Many table occurrences can share one entity type, so each type's columns are built once.
    columns_by_type: dict[str, tuple[FileMakerColumn, ...]] = {}
    total_columns = 0
    prefix = f"{namespace_name}."
    for set_name, type_ref in _entity_sets(namespace).items():
        type_name = type_ref[len(prefix) :] if type_ref.startswith(prefix) else type_ref.rsplit(".", 1)[-1]
        entity_type = namespace.get(type_name)
        if not isinstance(entity_type, dict):
            continue
        if type_name not in columns_by_type:
            columns_by_type[type_name] = _columns(entity_type)
        columns = columns_by_type[type_name]
        # Discovery lists the columns of every table, so a small `$metadata` that points many sets
        # at one wide type would otherwise expand into a very large schema response.
        total_columns += len(columns)
        if total_columns > MAX_DISCOVERED_COLUMNS:
            raise FileMakerODataError(
                f"FileMaker $metadata lists more than {MAX_DISCOVERED_COLUMNS} columns across its tables"
            )
        key = entity_type.get("$Key")
        comment = entity_type.get("@FMComment")
        tables[set_name] = FileMakerTable(
            name=set_name,
            columns=columns,
            key=tuple(str(field) for field in key) if isinstance(key, list) else (),
            comment=str(comment) if comment else None,
        )
    return tables


def list_tables(host: Optional[str], auth: FileMakerAuth, database: str) -> dict[str, FileMakerTable]:
    root = database_root(host, auth, database)
    # Plain JSON: `odata.metadata=none` also strips the annotations discovery reads, such as
    # `@VersionID` and `@FMComment`.
    return parse_metadata(_get_json(make_session(auth), f"{root}/$metadata", headers={"Accept": _METADATA_ACCEPT}))


def list_databases(host: Optional[str], auth: FileMakerAuth) -> list[str]:
    """The databases the credentials can open over OData, from the service's `$metadata`.

    FileMaker lists each hosted file once, without the `.fmp12` extension. An OttoFMS API key
    belongs to one database, so OttoFMS can list fewer files than the server hosts.
    """
    path = OTTO_ODATA_PATH if auth.uses_otto else ODATA_PATH
    data = _get_json(make_session(auth), f"{normalize_host(host)}{path}/$metadata")
    entries = data.get("value") if isinstance(data, dict) else None
    if not isinstance(entries, list):
        raise FileMakerODataError(f"{NON_JSON_RESPONSE_ERROR}: the database list has no `value` list")
    return sorted({str(entry["name"]) for entry in entries if isinstance(entry, dict) and entry.get("name")})


def count_rows(host: Optional[str], auth: FileMakerAuth, database: str, table: str) -> int | None:
    root = database_root(host, auth, database)
    response = make_session(auth).get(f"{root}/{quote(table, safe='')}/$count", timeout=REQUEST_TIMEOUT_SECONDS)
    if not response.ok:
        return None
    try:
        return int(response.text.strip())
    except ValueError:
        return None


def validate_credentials(host: Optional[str], auth: FileMakerAuth, database: str) -> tuple[bool, str | None]:
    if missing := auth.missing_credentials_error():
        return False, missing
    try:
        root = database_root(host, auth, database)
    except ValueError as e:
        return False, str(e)
    try:
        _get_json(make_session(auth), root)
    except FileMakerODataError as e:
        message = str(e)
        if message.startswith(API_KEY_WRONG_DATABASE_ERROR):
            return False, f"The OttoFMS API key does not have access to the database {database!r}."
        if message.startswith(AUTH_FAILED_ERROR):
            return (
                False,
                "FileMaker rejected the credentials. Check them, and check that the account's privilege set has the fmodata extended privilege.",
            )
        if message.startswith(DATABASE_NOT_OPEN_ERROR):
            return (
                False,
                f"FileMaker Server could not open the database {database!r}. Check the name and that the file is hosted.",
            )
        if message.startswith(NON_JSON_RESPONSE_ERROR):
            return False, message
        return False, f"Could not connect to FileMaker OData: {message}"
    except requests.RequestException:
        return (
            False,
            "Could not connect to the FileMaker Server. Check the server URL and that it is reachable over https.",
        )
    return True, None


def _candidate(name: str, field_type: IncrementalFieldType, nullable: bool) -> IncrementalField:
    field = incremental_field(name, field_type)
    field["nullable"] = nullable
    return field


def incremental_fields_for(table: FileMakerTable) -> list[IncrementalField]:
    """Timestamp fields and ROWID, best first.

    FileMaker marks the field that changes on every edit with `@VersionID` (the modification
    timestamp), so that field leads when the table has one. The shared ranking orders the rest.
    """
    candidates = [
        _candidate(column.name, IncrementalFieldType.DateTime, column.nullable)
        for column in table.syncable_columns
        if column.edm_type == "Edm.DateTimeOffset" and not column.is_collection
    ]
    # ROWID only grows, so it can drive append syncs of tables whose records are never edited.
    candidates.append(_candidate(ROWID, IncrementalFieldType.Integer, False))

    ranked = rank_incremental_fields(candidates)
    for field in ranked:
        if field["field"] == ROWID:
            field["notes"] = [
                *field.get("notes", []),
                "ROWID only picks up new records, not edits. It restarts when the records are imported into a new file.",
            ]
    version_fields = {column.name for column in table.columns if column.is_version_id}
    leading = next((field for field in ranked if field["field"] in version_fields), None)
    if leading is None:
        return ranked
    ordered = [leading, *(field for field in ranked if field is not leading)]
    for field in ordered:
        field["recommended"] = field is leading
    return ordered


def primary_keys_for(table: FileMakerTable) -> list[str]:
    return list(table.key) if table.key else [ROWID]


def _odata_timestamp(value: Any) -> str:
    """An OData DateTimeOffset literal. FileMaker rejects one without a time zone."""
    parsed = parse_datetime_value(value)
    if parsed is None:
        raise ValueError(f"Cannot read the incremental value {value!r} as a timestamp")
    return format_datetime(parsed, "iso_z")


def _odata_rowid(value: Any) -> int:
    return int(value)


def build_page_query(
    *,
    select: list[str] | None,
    incremental_field: str | None,
    lower_bound: Any,
    after_rowid: int | None,
    after_value: str | None,
    is_append: bool = False,
) -> str:
    """The query for one page, walked with a keyset so that no page depends on an offset.

    Full refresh, and incremental on ROWID, order by ROWID and continue after the last ROWID.
    Incremental on a timestamp orders by (timestamp, ROWID) and continues after the last pair,
    so records that share a timestamp are neither skipped nor repeated across pages.
    """
    filters: list[str] = []
    if incremental_field and incremental_field != ROWID:
        field = quote_identifier(incremental_field)
        # A record without a value can't be placed on the keyset, and has never been modified.
        filters.append(f"{field} ne null")
        if after_rowid is not None and after_value is not None:
            last = _odata_timestamp(after_value)
            filters.append(f"({field} gt {last} or ({field} eq {last} and {ROWID} gt {after_rowid}))")
        elif lower_bound is not None:
            # An incremental sync uses `ge`, so a record saved in the same second as the last sync
            # ended is not skipped, and the merge on the primary key absorbs the rows read twice.
            # An append sync never merges, so it uses `gt` to not add the boundary rows again.
            operator = "gt" if is_append else "ge"
            filters.append(f"{field} {operator} {_odata_timestamp(lower_bound)}")
        orderby = f"{field},{ROWID}"
    else:
        start = after_rowid
        if incremental_field == ROWID and lower_bound is not None:
            start = max(start or 0, _odata_rowid(lower_bound))
        if start is not None:
            filters.append(f"{ROWID} gt {start}")
        orderby = ROWID

    options: list[tuple[str, str]] = []
    if select is not None:
        options.append(("select", ",".join(quote_identifier(name) for name in select)))
    if filters:
        options.append(("filter", " and ".join(filters)))
    options.append(("orderby", orderby))
    options.append(("top", str(PAGE_SIZE)))
    return build_query(options)


def _row_shaper(table: FileMakerTable) -> Callable[[dict[str, Any]], dict[str, Any]]:
    timestamp_columns = {c.name for c in table.columns if c.edm_type == "Edm.DateTimeOffset" and not c.is_collection}
    date_columns = {c.name for c in table.columns if c.edm_type == "Edm.Date" and not c.is_collection}

    def shape(row: dict[str, Any]) -> dict[str, Any]:
        shaped: dict[str, Any] = {}
        for key, value in row.items():
            if key.startswith("@"):
                continue
            if value is not None and key in timestamp_columns:
                value = parse_datetime_value(value) or value
            elif isinstance(value, str) and key in date_columns:
                try:
                    value = datetime.date.fromisoformat(value)
                except ValueError:
                    pass
            shaped[key] = value
        return shaped

    return shape


def resolve_select(
    table: FileMakerTable,
    enabled_columns: list[str] | None,
    incremental_field: str | None = None,
    primary_keys: list[str] | None = None,
) -> list[str] | None:
    """The `$select` list, or None to let FileMaker return every field.

    `$select` is sent only when it changes the result: when the user picked columns, or when
    the table has container fields to leave out. A table with hundreds of fields would
    otherwise put a very long `$select` in every URL.
    """
    syncable = table.syncable_columns
    if enabled_columns:
        enabled = set(enabled_columns)
        names = [column.name for column in syncable if column.name in enabled]
    elif len(syncable) != len(table.columns):
        names = [column.name for column in syncable]
    else:
        return None
    # ROWID is the keyset, the incremental timestamp is read from each row, and the merge matches
    # rows on the primary key, so all of them stay when the user turns their columns off.
    required = [ROWID, ROWMODID, *([incremental_field] if incremental_field else []), *(primary_keys or [])]
    return [*names, *(column for column in dict.fromkeys(required) if column not in names)]


def iter_rows(
    *,
    host: Optional[str],
    auth: FileMakerAuth,
    database: str,
    table: FileMakerTable,
    select: list[str] | None,
    incremental_field: str | None,
    lower_bound: Any,
    resumable_source_manager: ResumableSourceManager[FileMakerResumeConfig],
    logger: FilteringBoundLogger,
    is_append: bool = False,
) -> Iterator[list[dict[str, Any]]]:
    root = database_root(host, auth, database)
    url = f"{root}/{quote(table.name, safe='')}"
    session = make_session(auth)
    shape = _row_shaper(table)

    after_rowid: int | None = None
    after_value: str | None = None
    if resumable_source_manager.can_resume():
        state = resumable_source_manager.load_state()
        if state is not None:
            after_rowid, after_value = state.last_rowid, state.last_incremental_value
            logger.info(f"FileMaker: resuming {table.name!r} after ROWID {after_rowid}")

    while True:
        query = build_page_query(
            select=select,
            incremental_field=incremental_field,
            lower_bound=lower_bound,
            after_rowid=after_rowid,
            after_value=after_value,
            is_append=is_append,
        )
        data = _get_json(session, f"{url}?{query}")
        rows = data.get("value") if isinstance(data, dict) else None
        if not isinstance(rows, list):
            raise FileMakerODataError(f"{NON_JSON_RESPONSE_ERROR}: a page has no `value` list")
        if not rows:
            return

        last = rows[-1]
        if last.get(ROWID) is None:
            raise FileMakerODataError("FileMaker returned rows without ROWID, so the sync cannot page through them")
        next_rowid = int(last[ROWID])
        next_value = None
        if incremental_field and incremental_field != ROWID:
            raw = last.get(incremental_field)
            next_value = str(raw) if raw is not None else None
        if (next_rowid, next_value) == (after_rowid, after_value):
            raise FileMakerODataError("FileMaker pagination is not advancing")
        after_rowid, after_value = next_rowid, next_value
        # Staged before the yield: the pipeline commits staged state right after it writes this
        # page, and a worker shutdown can end the run before control comes back here.
        resumable_source_manager.save_state(
            FileMakerResumeConfig(last_rowid=after_rowid, last_incremental_value=after_value)
        )
        yield [shape(row) for row in rows]
        if len(rows) < PAGE_SIZE:
            return


def filemaker_source(
    *,
    host: Optional[str],
    auth: FileMakerAuth,
    database: str,
    inputs: SourceInputs,
    resumable_source_manager: ResumableSourceManager[FileMakerResumeConfig],
) -> SourceResponse:
    tables = list_tables(host, auth, database)
    table = tables.get(inputs.schema_name)
    if table is None:
        raise FileMakerODataError(
            f"{TABLE_NOT_FOUND_ERROR}: {inputs.schema_name!r} is not in the database's OData metadata"
        )

    incremental_field: str | None = None
    lower_bound: Any = None
    if inputs.should_use_incremental_field and inputs.incremental_field:
        incremental_field = inputs.incremental_field
        if incremental_field != ROWID and table.column(incremental_field) is None:
            raise FileMakerODataError(f"{FIELD_NOT_FOUND_ERROR}: {incremental_field!r} is not in {table.name!r}")
        lower_bound = inputs.db_incremental_field_last_value

    primary_keys = list(inputs.primary_keys) if inputs.primary_keys else primary_keys_for(table)
    select = resolve_select(table, inputs.enabled_columns, incremental_field, primary_keys)

    return SourceResponse(
        name=inputs.schema_name,
        items=lambda: iter_rows(
            host=host,
            auth=auth,
            database=database,
            table=table,
            select=select,
            incremental_field=incremental_field,
            lower_bound=lower_bound,
            resumable_source_manager=resumable_source_manager,
            logger=inputs.logger,
            is_append=inputs.sync_type == ExternalDataSchemaSyncType.APPEND,
        ),
        primary_keys=primary_keys,
        # Every read orders by the incremental field (or ROWID), ascending.
        sort_mode="asc",
    )
