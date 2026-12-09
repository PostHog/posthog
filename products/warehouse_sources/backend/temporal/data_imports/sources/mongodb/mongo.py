from __future__ import annotations

import re
import math
import uuid
import base64
import socket
import datetime
import contextlib
import collections
from collections.abc import Callable, Iterator, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Optional
from urllib.parse import unquote_plus, urlparse

import certifi
import structlog
import dns.resolver
import dns.exception
from bson import Binary, DatetimeMS, Decimal128, ObjectId, Timestamp, json_util
from bson.binary import UuidRepresentation
from bson.code import Code
from bson.codec_options import DatetimeConversion
from bson.dbref import DBRef
from bson.json_util import JSONMode, JSONOptions
from pymongo import ASCENDING, DESCENDING, MongoClient, pool_shared
from pymongo.collection import Collection
from pymongo.common import validate
from pymongo.cursor import Cursor
from pymongo.database import Database
from pymongo.errors import (
    ConfigurationError,
    CursorNotFound,
    ExecutionTimeout,
    OperationFailure,
    PyMongoError,
    ServerSelectionTimeoutError,
)
from pymongo.monitoring import (
    ServerHeartbeatFailedEvent,
    ServerHeartbeatListener,
    ServerHeartbeatStartedEvent,
    ServerHeartbeatSucceededEvent,
)
from pymongo.pool_options import PoolOptions
from pymongo.server_description import ServerDescription
from pymongo.uri_parser import parse_uri
from pymongo.uri_parser_shared import _validate_uri
from structlog.types import FilteringBoundLogger

from posthog.cloud_utils import is_cloud
from posthog.dataclasses import frozen
from posthog.exceptions_capture import capture_exception
from posthog.security.oob_domains import OOB_DOMAIN_REFUSAL

from products.warehouse_sources.backend.temporal.data_imports.naming_convention import NamingConvention
from products.warehouse_sources.backend.temporal.data_imports.pipelines.core.consts import DEFAULT_CHUNK_SIZE
from products.warehouse_sources.backend.temporal.data_imports.pipelines.core.partitioning import (
    DEFAULT_PARTITION_TARGET_SIZE_IN_BYTES,
)
from products.warehouse_sources.backend.temporal.data_imports.pipelines.helpers import incremental_type_to_initial_value
from products.warehouse_sources.backend.temporal.data_imports.sources.common.mixins import (
    DATABASE_HOST_NOT_ALLOWED_ERROR,
    DATABASE_HOST_NOT_ALLOWED_GUIDANCE,
    TEMPORARY_HOST_RESOLUTION_PREFIX,
    HostNotAllowedError,
    TemporaryHostResolutionError,
    _is_host_safe,
    _single_host_error,
    check_oob_domain,
    check_resolved_addresses,
    log_connection_open,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.common.resumable import ResumableSourceManager
from products.warehouse_sources.backend.temporal.data_imports.sources.common.typings import SourceResponse
from products.warehouse_sources.backend.temporal.data_imports.sources.generated_configs.mongodb import (
    MongoDBSourceConfig,
)
from products.warehouse_sources.backend.types import IncrementalFieldType, PartitionSettings

# Schema inference settings
SCHEMA_INFERENCE_LIMIT = 10_000  # First 10k documents
SCHEMA_INFERENCE_TIMEOUT_MS = 45_000  # 45 seconds

# Server-side limits (`maxTimeMS`) on the metadata commands that run before the first document is
# read. The count runs the whole pipeline of a view, or scans a collection that has no index for
# the filter, and each attempt of the import runs it again. Its result is only a progress estimate.
ROW_COUNT_TIMEOUT_MS = 60_000
COLLECTION_STATS_TIMEOUT_MS = 30_000

# Client-side limits of each connection. pymongo has no socket timeout by default, so a server that
# stops answering holds a `find` or a `getMore` for as long as the socket stays open.
SERVER_SELECTION_TIMEOUT_MS = 10_000
CONNECT_TIMEOUT_MS = 10_000
# The wait for one answer from the server: the first batch of a cursor, or one `getMore`. A read
# that keeps returning batches starts a new wait with each one, so this is not a limit on the read.
# The data cursor gets no `maxTimeMS`, because the server counts that limit over the cursor as a
# whole and it would end a long read that is in good health.
SOCKET_TIMEOUT_MS = 10 * 60 * 1000
# A limit that the connection string sets itself is kept.
_CONNECTION_TIMEOUT_DEFAULTS: dict[str, int] = {
    "connectTimeoutMS": CONNECT_TIMEOUT_MS,
    "socketTimeoutMS": SOCKET_TIMEOUT_MS,
}

# Mongo yields whole documents (the full doc rides along under `data`), so a collection of large
# documents can OOM the worker when a chunk is materialised into a PyArrow table — before any Delta
# merge. Size the extraction chunk to a fixed byte budget: rows-per-chunk are derived from the average
# document size and clamped, and a chunk flushes at whichever of the byte/row limit is hit first.
MONGO_CHUNK_SIZE_BYTES = 100 * 1024 * 1024  # 100 MiB
MONGO_MIN_CHUNK_ROWS = 100
# Ceiling reuses the pipeline default so tiny documents keep the large, efficient chunk. The 100 MiB
# byte budget is the real OOM guard; this only caps row count when documents are small enough that
# many fit in that budget.
MONGO_MAX_CHUNK_ROWS = DEFAULT_CHUNK_SIZE


def _adaptive_chunk_size(avg_obj_size: int | None) -> int:
    """Rows per extraction chunk, sized so one chunk holds roughly MONGO_CHUNK_SIZE_BYTES of documents.

    Small documents keep the default (large, efficient) chunk; large documents get a small chunk so the
    conversion of a chunk into a PyArrow table stays bounded. Falls back to the default when the average
    document size is unknown.
    """
    if not avg_obj_size or avg_obj_size <= 0:
        return DEFAULT_CHUNK_SIZE
    rows = MONGO_CHUNK_SIZE_BYTES // avg_obj_size
    return max(MONGO_MIN_CHUNK_ROWS, min(MONGO_MAX_CHUNK_ROWS, rows))


def _convert_binary(value: Binary) -> str:
    """Convert a bson.Binary to a safe string representation.

    Subtype 4 (standard UUID) is decoded to uuid.UUID by PyMongo's
    uuidRepresentation=standard codec option before documents reach this helper,
    so only legacy subtype 3 (16-byte UUIDs from older drivers) is handled here
    as a UUID. Byte ordering may differ from the application's encoding but a
    canonical string is preferable to a Python bytes repr, which is ambiguous
    and unparseable in SQL. Any other subtype falls back to base64 so the raw
    bytes round-trip safely.
    """
    if len(value) == 16 and value.subtype == 3:
        return str(uuid.UUID(bytes=bytes(value)))
    return base64.b64encode(bytes(value)).decode("ascii")


def _convert_datetime_ms(value: DatetimeMS) -> Any:
    """Convert a bson.DatetimeMS (used for out-of-range BSON datetimes under
    DATETIME_AUTO) to a native datetime when possible, else None.

    DATETIME_AUTO returns DatetimeMS only when the value cannot be represented
    as a Python datetime (year <1 or >9999). In-range values arrive as
    datetime directly and never enter this branch. Returning None for the
    unrepresentable cases means a single malformed row does not fail the sync
    and preserves nullability on downstream date columns.
    """
    # as_datetime uses the default codec (non-AUTO) and raises bson.errors.InvalidBSON
    # on out-of-range values. We intentionally swallow any conversion failure —
    # the helper's job is "represent as datetime or null" and we never want a
    # malformed date to abort a sync.
    try:
        return value.as_datetime()
    except Exception:
        return None


def _safe_doc_id_repr(doc: Any) -> str:
    """Best-effort stringification of _id for logging purposes only. Must never raise."""
    try:
        return str(doc.get("_id"))
    except Exception:
        return "<unavailable>"


def _process_doc_with_field_logging(
    doc: dict[str, Any], collection_name: str, logger: FilteringBoundLogger
) -> dict[str, Any]:
    """Apply _process_nested_value to each top-level field. If conversion fails for
    any field, log the collection, document _id, and field name to give the error a
    precise location, then re-raise so the sync fails fast. We do NOT substitute
    failed fields with None — silently nulling would hide data loss.
    """
    processed: dict[str, Any] = {}
    for key, value in doc.items():
        try:
            processed[key] = _process_nested_value(value)
        except Exception as e:
            logger.exception(
                f"MongoDB sync: failed to process field '{key}' in collection={collection_name} "
                f"_id={_safe_doc_id_repr(doc)}: {type(e).__name__}: {e}",
            )
            raise
    return processed


def _process_nested_value(value: Any) -> Any:
    """Process a nested value, converting ObjectIds/UUIDs/Binary to strings
    and normalising out-of-range BSON datetimes to None."""
    if isinstance(value, ObjectId):
        return str(value)
    # Binary must be checked before bytes — bson.Binary subclasses bytes.
    elif isinstance(value, Binary):
        return _convert_binary(value)
    elif isinstance(value, uuid.UUID):
        return str(value)
    elif isinstance(value, DatetimeMS):
        return _convert_datetime_ms(value)
    elif isinstance(value, dict):
        return {key: _process_nested_value(val) for key, val in value.items()}
    elif isinstance(value, list):
        return [_process_nested_value(item) for item in value]
    else:
        return value


@frozen
class CollectionIndexKeys:
    """The fields that lead an index the read path can use, under the rule of `_serves_range_and_sort`.

    `WHERE field >= last_max` queries are only accelerated by an index whose leading key is
    `field`; a non-leading position in a compound index doesn't support that access pattern.
    """

    leading: frozenset[str]


def get_index_keys(collection: Collection) -> CollectionIndexKeys | None:
    """Read a collection's index keys in one round trip.

    Returns None when index discovery fails, so the caller can tell "this collection has no
    matching index" apart from "we don't know what this collection is indexed on".
    """
    try:
        leading: set[str] = set()
        for index in collection.list_indexes():
            keys = index.get("key")
            if not keys:
                continue
            first_key = next(iter(keys.keys()), None)
            if first_key is not None and _serves_range_and_sort({**index, "key": list(keys.items())}, first_key):
                leading.add(first_key)
        return CollectionIndexKeys(leading=frozenset(leading))
    except Exception as e:
        structlog.get_logger().warning("Failed to read index keys for MongoDB collection", exc_info=e)
        return None


def get_index_keys_by_collection(db: Database, collection_names: list[str]) -> dict[str, CollectionIndexKeys | None]:
    """Read index keys for several collections at once.

    Schema discovery answers a blocking HTTP request, so one round trip per collection in series
    runs a database with many collections past that request's gateway deadline. Bounded the same
    way as the schema-inference pool above.
    """
    if not collection_names:
        return {}

    with ThreadPoolExecutor(max_workers=min(len(collection_names), 4)) as executor:
        results = executor.map(get_index_keys, [db[name] for name in collection_names])
        return dict(zip(collection_names, results))


def filter_mongo_incremental_fields(columns: list[tuple[str, str]]) -> list[tuple[str, IncrementalFieldType]]:
    # A field with no index is still offered. The caller marks it `is_indexed: False`, so the user
    # sees the full-scan warning instead of losing the field as a cursor.
    results: list[tuple[str, IncrementalFieldType]] = []

    for column_name, type in columns:
        type = type.lower()
        if type == "timestamp":
            results.append((column_name, IncrementalFieldType.Timestamp))
        elif type == "integer":
            results.append((column_name, IncrementalFieldType.Integer))
        elif type == "double":
            results.append((column_name, IncrementalFieldType.Numeric))
        elif column_name == "_id" and type == "string":
            results.append((column_name, IncrementalFieldType.ObjectID))

    return results


def _build_query(
    should_use_incremental_field: bool,
    incremental_field: Optional[str],
    incremental_field_type: Optional[IncrementalFieldType],
    db_incremental_field_last_value: Optional[Any],
    upper_bound: Optional[Any] = None,
) -> dict[str, Any]:
    query: dict[str, Any] = {}

    if not should_use_incremental_field:
        return query

    if incremental_field is None or incremental_field_type is None:
        raise ValueError("incremental_field and incremental_field_type can't be None")

    numeric = incremental_field_type in (IncrementalFieldType.Integer, IncrementalFieldType.Numeric)
    if db_incremental_field_last_value is None and numeric:
        # The generic initial value of 0 would leave out zero and negative values on the first sync.
        query = {incremental_field: {"$gte": float("-inf"), "$exists": True}}
    else:
        if db_incremental_field_last_value is None:
            db_incremental_field_last_value = incremental_type_to_initial_value(incremental_field_type)
        if incremental_field_type == IncrementalFieldType.ObjectID:
            db_incremental_field_last_value = _coerce_object_id_cursor(db_incremental_field_last_value)
        query = {incremental_field: {"$gt": db_incremental_field_last_value, "$exists": True}}

    if upper_bound is not None:
        query[incremental_field]["$lte"] = upper_bound

    return query


def _coerce_object_id_cursor(last_value: Any) -> Any:
    """`_id` is offered as an ObjectID incremental cursor, but MongoDB `_id` values aren't
    always ObjectIds — collections frequently key on UUIDs or other strings. Only wrap the
    cursor in ObjectId when it's a valid 24-char hex id; otherwise compare the raw string so
    a non-ObjectId `_id` doesn't raise InvalidId and permanently break every incremental sync.
    """
    value = str(last_value)
    return ObjectId(value) if ObjectId.is_valid(value) else value


# No node was selectable, or the outbound host policy refused every one. The extraction read
# that follows cannot succeed either, so a best-effort probe that swallows one of these spends a
# whole server-selection window of worker time before the attempt fails anyway. Re-raise instead.
_UNREACHABLE_CLUSTER_ERRORS = (ServerSelectionTimeoutError, HostNotAllowedError)


class _OutboundHostPolicy(ServerHeartbeatListener):
    """Carries a client's team to `_create_checked_connection`.

    pymongo gives the client's event listeners to the connection pools of its monitors and of its
    operations, so every socket the client opens can find the team here. A heartbeat listener is
    used because pymongo publishes those events directly. A server or topology listener makes the
    client queue one event per seed in a 100-entry queue, and a larger SRV answer blocks the
    client's construction.
    """

    def __init__(self, team_id: int) -> None:
        self.team_id = team_id

    def started(self, event: ServerHeartbeatStartedEvent) -> None:
        pass

    def succeeded(self, event: ServerHeartbeatSucceededEvent) -> None:
        pass

    def failed(self, event: ServerHeartbeatFailedEvent) -> None:
        pass


def _refuse_oob_domain(host: str, team_id: int) -> None:
    # A lookup of an out-of-band interaction domain already reaches whoever runs it, so this runs
    # before any DNS lookup of the host.
    if check_oob_domain(host, team_id) is not None:
        raise HostNotAllowedError(f"{DATABASE_HOST_NOT_ALLOWED_ERROR}: {OOB_DOMAIN_REFUSAL}")
    # The domain matcher skips a name that holds "/" or "@". A server's hello reply can list a member
    # with such a name, which `_create_checked_connection` looks up, so refuse it first.
    if is_cloud() and (malformed_host_error := _single_host_error(host)) is not None:
        raise HostNotAllowedError(f"{DATABASE_HOST_NOT_ALLOWED_ERROR}: {malformed_host_error}")


_pymongo_create_connection = pool_shared._create_connection


def _create_checked_connection(address: tuple[str, int | None], options: PoolOptions) -> socket.socket:
    """Open a socket for a client of this source only to an address the outbound policy allows.

    pymongo resolves the host again for every socket, from its monitors and from its operations,
    and calls a custom server selector for neither a Single nor a LoadBalanced topology. A check
    made once on the name can therefore approve one answer while the socket connects to another.
    This resolves the host once, checks every answer, and dials only those addresses. The socket
    is then wrapped in TLS against the original hostname, because pymongo does that with the
    address it passed in.
    """
    listeners = options._event_listeners.event_listeners() if options._event_listeners else []
    policy = next((listener for listener in listeners if isinstance(listener, _OutboundHostPolicy)), None)
    if policy is None:
        return _pymongo_create_connection(address, options)

    host, port = address
    _refuse_oob_domain(host, policy.team_id)
    is_unix_socket = host.endswith(".sock")
    # The policy checks the bare address. A link-local IPv6 address only routes through the
    # interface that getaddrinfo returns beside it, so the dial target keeps that scope.
    dial_targets: dict[str, str] = {}
    if not is_unix_socket:
        family = socket.AF_UNSPEC if socket.has_ipv6 and host != "localhost" else socket.AF_INET
        for *_, sockaddr in socket.getaddrinfo(host, port, family=family, type=socket.SOCK_STREAM):
            checked_address = str(sockaddr[0])
            scope_id = sockaddr[3] if len(sockaddr) == 4 else 0
            dial_targets.setdefault(checked_address, f"{checked_address}%{scope_id}" if scope_id else checked_address)

    resolution = check_resolved_addresses(host, list(dial_targets), policy.team_id, port=port)
    if resolution.connect_host is None:
        raise HostNotAllowedError(
            f"{DATABASE_HOST_NOT_ALLOWED_ERROR}: {resolution.error or DATABASE_HOST_NOT_ALLOWED_GUIDANCE}"
        )
    if is_unix_socket:
        return _pymongo_create_connection(address, options)

    error: OSError | None = None
    for checked_address in resolution.addresses:
        try:
            return _pymongo_create_connection((dial_targets.get(checked_address, checked_address), port), options)
        except OSError as e:
            error = e
    raise error or OSError(f"{host}: no address to connect to")


# pymongo has no supported hook on the path that opens a socket. Both its monitor pools and its
# operation pools call `pool_shared._create_connection` by name, so this replaces it there.
# `_OutboundHostPolicy` limits the check to clients of this source.
pool_shared._create_connection = _create_checked_connection  # ty: ignore[invalid-assignment]


def _make_safe_server_selector(team_id: int) -> Callable[[list[ServerDescription]], list[ServerDescription]]:
    """Create a PyMongo server_selector that rejects servers resolving to internal IPs.

    Runs on every topology update (including SRV re-resolution), preventing
    TOCTOU attacks where DNS records change after initial validation.
    """

    def selector(server_descriptions: list[ServerDescription]) -> list[ServerDescription]:
        safe = []
        rejection: str | None = None
        for server in server_descriptions:
            host = server.address[0]
            is_safe, error = _is_host_safe(host, team_id)
            if is_safe:
                safe.append(server)
            elif rejection is None and not (error or "").startswith(TEMPORARY_HOST_RESOLUTION_PREFIX):
                rejection = error or DATABASE_HOST_NOT_ALLOWED_GUIDANCE
        # pymongo only calls a custom selector with at least one candidate, so an empty result
        # after a policy rejection means every member was refused. Returning [] instead would let
        # server selection time out as an ordinary unreachable-cluster error, which retries on
        # every schedule and keeps the monitors handshaking with a host the policy already refused.
        # Raising the shared host error stops the schedule and gives the user the fix. A resolver
        # that never answered is not a policy decision, so it leaves `rejection` unset and the
        # empty selection retries as before.
        if not safe and rejection is not None:
            raise HostNotAllowedError(f"{DATABASE_HOST_NOT_ALLOWED_ERROR}: {rejection}")
        return safe

    return selector


# Only mechanisms that sign in with the username and password in the string are allowed. The
# other mechanisms (MONGODB-OIDC, MONGODB-AWS, MONGODB-X509, GSSAPI) get their credential from the
# host that runs the client, which is our pod and not the customer's machine, and send it to the
# server the string names. `authMechanismProperties` only configures those mechanisms.
_PASSWORD_AUTH_MECHANISMS = frozenset({"DEFAULT", "SCRAM-SHA-1", "SCRAM-SHA-256"})
_AUTH_MECHANISM_OPTION = "authmechanism"
_AUTH_MECHANISM_PROPERTIES_OPTION = "authmechanismproperties"
UNSUPPORTED_AUTH_OPTION_ERROR = "Connection string sets an authentication mechanism PostHog does not support"

# pymongo opens these paths on our host, so a path from the customer's machine never works there.
# A revocation list or a client certificate has no replacement, so the client refuses those rather
# than connect without them. `tlsCAFile` is not on the allowlist below, because the CA bundle
# always comes from the `tlsCAFile` keyword (AWS's DocumentDB string names `global-bundle.pem`).
_UNSUPPORTED_FILE_OPTIONS = frozenset({"tlscertificatekeyfile", "tlscrlfile"})
UNSUPPORTED_FILE_OPTION_ERROR = "Connection string names a certificate file PostHog cannot read"

# The connection string options that reach `MongoClient`, as keyword arguments. The client always
# gets the string without its options, so any other option has no effect: the ones a customer's
# string usually carries (retryWrites, w, maxPoolSize) tune writes and the connection pool, which a
# read-only import does not use. `tls` and `ssl` are not here because the client always uses TLS.
# The three `tlsAllow*`/`tlsInsecure` options stay, because a DocumentDB cluster behind a load
# balancer and a self-signed cluster cannot connect without them. They weaken only the connection
# to the source owner's own server, which the owner chose.
_ALLOWED_CLIENT_OPTIONS = {
    name.lower(): name
    for name in (
        "replicaSet",
        "directConnection",
        "loadBalanced",
        "readPreference",
        "readPreferenceTags",
        "maxStalenessSeconds",
        "readConcernLevel",
        "srvServiceName",
        "srvMaxHosts",
        "compressors",
        "zlibCompressionLevel",
        "authSource",
        "authMechanism",
        "appName",
        "tlsAllowInvalidHostnames",
        "tlsAllowInvalidCertificates",
        "tlsInsecure",
        "connectTimeoutMS",
        "socketTimeoutMS",
        "timeoutMS",
    )
}
# Each occurrence adds a tag set. pymongo decodes the tags itself, so the value stays encoded.
_READ_PREFERENCE_TAGS_OPTION = "readpreferencetags"
# pymongo gives this keyword to the SRV resolver before it validates keywords, and the resolver
# compares it with a host count, so it must already be an int.
_SRV_MAX_HOSTS_OPTION = "srvmaxhosts"
# pymongo refuses this option for a `mongodb+srv` string only when the string carries it. As a
# keyword it makes a Single topology, for which pymongo never calls `_make_safe_server_selector`.
_DIRECT_CONNECTION_OPTION = "directconnection"
_SRV_SCHEME = "mongodb+srv://"


class UnsupportedConnectionOptionError(ValueError):
    pass


class UnsupportedAuthOptionError(UnsupportedConnectionOptionError):
    pass


def _client_arguments(connection_string: str) -> tuple[str, dict[str, Any]]:
    """The string without its options, and the allowed options as keyword arguments. Raises when
    the string names a file that has no replacement, an authentication mechanism other than a
    username and password, or `directConnection=true` on a `mongodb+srv` string."""
    # pymongo reads everything after the first `?` as options, so the address it gets has none.
    address, _, query = connection_string.partition("?")
    options: dict[str, Any] = {}
    for option in re.split(r"[&;]", query) if query else []:
        key, _, value = option.partition("=")
        key = key.lower()
        if key in _UNSUPPORTED_FILE_OPTIONS:
            raise UnsupportedConnectionOptionError(UNSUPPORTED_FILE_OPTION_ERROR)
        # A repeated option is checked on every occurrence, not only on the one that is kept.
        if key == _AUTH_MECHANISM_PROPERTIES_OPTION or (
            key == _AUTH_MECHANISM_OPTION and unquote_plus(value).upper() not in _PASSWORD_AUTH_MECHANISMS
        ):
            raise UnsupportedAuthOptionError(UNSUPPORTED_AUTH_OPTION_ERROR)
        name = _ALLOWED_CLIENT_OPTIONS.get(key)
        if name is None:
            continue
        raw = value if key == _READ_PREFERENCE_TAGS_OPTION else unquote_plus(value)
        # pymongo drops an option with an invalid value from the string and the client still opens,
        # but it raises for the same value as a keyword. The validated value is not passed on,
        # because pymongo validates keywords again and a timeout comes back in seconds, not ms.
        try:
            _, validated = validate(name, [raw] if key == _READ_PREFERENCE_TAGS_OPTION else raw)
        except (ValueError, TypeError, ConfigurationError):
            continue
        if key == _DIRECT_CONNECTION_OPTION and validated and address.startswith(_SRV_SCHEME):
            raise ConfigurationError(f"Cannot specify directConnection=true with {_SRV_SCHEME} URIs")
        if key == _READ_PREFERENCE_TAGS_OPTION:
            options.setdefault(name, []).append(raw)
        else:
            options[name] = validated if key == _SRV_MAX_HOSTS_OPTION else raw
    return address, options


def _check_single_seed(seeds: Sequence[tuple[str, Any]], team_id: int) -> None:
    """Refuse a client whose only seed is a host the outbound policy forbids.

    pymongo never calls a custom server selector for a Single or LoadBalanced topology, so
    `_make_safe_server_selector` never sees those servers. Only a client with one seed can end up
    in either topology: directConnection, loadBalanced (also from a DNS TXT record), or a lone
    standalone server.
    """
    # `parse_uri` keeps a repeated host, while the client keeps one entry per host.
    unique_seeds = set(seeds)
    if len(unique_seeds) != 1:
        return
    host = next(iter(unique_seeds))[0]
    is_safe, error = _is_host_safe(host, team_id)
    if is_safe:
        return
    if (error or "").startswith(TEMPORARY_HOST_RESOLUTION_PREFIX):
        raise TemporaryHostResolutionError(host)
    raise HostNotAllowedError(f"{DATABASE_HOST_NOT_ALLOWED_ERROR}: {error or DATABASE_HOST_NOT_ALLOWED_GUIDANCE}")


@contextlib.contextmanager
def mongo_client(connection_string: str, team_id: int, tls_ca_file: str | None = None) -> Iterator[MongoClient]:
    """Open a client for one source. `tls_ca_file` replaces the public CA bundle, for a server whose
    certificate a private CA signs (AWS DocumentDB)."""
    # rpartition strips credentials; multiple hosts stay comma-joined as-is.
    log_connection_open(db_host=urlparse(connection_string).netloc.rpartition("@")[2], team_id=team_id)
    address, options = _client_arguments(connection_string)
    kwargs: dict[str, Any] = {
        "serverSelectionTimeoutMS": SERVER_SELECTION_TIMEOUT_MS,
        **_CONNECTION_TIMEOUT_DEFAULTS,
        **options,
        "tls": True,
        "tlsCAFile": tls_ca_file or certifi.where(),
        "server_selector": _make_safe_server_selector(team_id),
        "event_listeners": [_OutboundHostPolicy(team_id)],
        # With `connect` false (pymongo's default on a FaaS host) the SRV lookup waits for the first
        # operation, and `_check_single_seed` would then check the SRV name instead of its hosts.
        "connect": True,
        # Decode BSON Binary subtype 4 as native uuid.UUID instead of bson.Binary,
        # so UUID primary keys don't leak as Python bytes repr downstream.
        # Subtype 3 stays as Binary under STANDARD and is handled in _convert_binary.
        # MongoClient's uuidRepresentation kwarg rejects the UuidRepresentation enum
        # and only accepts the lowercase string form, unlike datetime_conversion which
        # accepts the DatetimeConversion enum directly.
        "uuidRepresentation": "standard",
        # Out-of-range dates (e.g. year 0, year > 9999) become DatetimeMS instead
        # of raising InvalidBSON during cursor iteration. We then convert DatetimeMS
        # to None in _process_nested_value so a single bad row doesn't fail the sync.
        "datetime_conversion": DatetimeConversion.DATETIME_AUTO,
        # A BSON string is supposed to be valid UTF-8, but a document written by a buggy
        # driver or migrated from a different encoding can hold a string field that isn't.
        # The default ("strict") raises InvalidBSON while decoding the whole getMore batch,
        # which fails the sync for every document in it, not just the malformed one. "replace"
        # substitutes U+FFFD for the bad bytes so the batch still decodes.
        "unicode_decode_error_handler": "replace",
    }
    if address.startswith("mongodb+srv://"):
        # pymongo's own parser, which makes no DNS lookup, gives the exact name it will resolve. A
        # generic URL parser reads some strings differently, such as a `#` in the password.
        srv_name = _validate_uri(address, validate=False, warn=True, normalize=False)["fqdn"]
        _refuse_oob_domain(srv_name or "", team_id)
    # The client's monitor dials the seed as soon as the client opens, so check before it exists.
    # `parse_uri` makes the same SRV and TXT lookups as the client, without opening a connection.
    seeds = parse_uri(
        address,
        warn=True,
        srv_service_name=options.get("srvServiceName"),
        srv_max_hosts=options.get("srvMaxHosts"),
    )["nodelist"]
    _check_single_seed(seeds, team_id)
    client: MongoClient = MongoClient(address, **kwargs)
    try:
        # The client makes its own SRV lookup, which can answer with other hosts than the one above.
        _check_single_seed(list(client.topology_description.server_descriptions()), team_id)
        yield client
    finally:
        client.close()


def get_server_metadata(connection_string: str, team_id: int, tls_ca_file: str | None = None) -> dict[str, Any]:
    """Probe the cluster for the MongoDB version it reports, and for its wire version.

    The driver refuses any server below its own wire-version floor, and that floor rises across
    pymongo releases, so whether a source survives a driver upgrade is a property of the source
    and not of our code. Nothing else records it, which makes the question unanswerable before an
    upgrade ships. AWS DocumentDB and Azure Cosmos DB's Mongo API report the MongoDB version they
    emulate, and that emulated version is what the driver gates on.
    """
    with mongo_client(connection_string, team_id, tls_ca_file) as client:
        # buildInfo is answered by every server version we accept and by the DocumentDB and Cosmos
        # DB Mongo APIs, whereas `hello` was added in MongoDB 5.0 and is missing from the older
        # emulation levels this probe most needs to identify. Asking for it also completes the
        # handshake that fills in the wire versions read below, so they cost no extra round trip.
        server_version = str(client.server_info().get("version") or "")
        # A node pymongo has not handshaked with reports wire version 0, which would read as older
        # than any real server and hide the true floor.
        descriptions = list(client.topology_description.server_descriptions().values())
        handshaked = [description for description in descriptions if description.is_server_type_known]

    metadata: dict[str, Any] = {
        "engine": "mongodb",
        "server_version": server_version,
        # Server selection returns as soon as one node is usable, so a replica set can still hold
        # members this probe never handshaked with. Both counts are recorded because a reading that
        # skipped an older secondary would otherwise pass as an all-clear: it is complete only
        # where the two agree.
        "handshaked_nodes": len(handshaked),
        "topology_nodes": len(descriptions),
    }
    # pymongo rejects a whole topology when any single node sits below its floor, so the weakest
    # node is what decides whether an upgrade cuts this source off.
    if handshaked:
        metadata["wire_version"] = min(description.max_wire_version for description in handshaked)
    return metadata


def _get_partition_settings(
    collection: Collection, collection_name: str, partition_size_bytes: int = DEFAULT_PARTITION_TARGET_SIZE_IN_BYTES
) -> PartitionSettings | None:
    """Get partition settings for given MongoDB collection."""
    try:
        # Get collection stats
        stats = collection.database.command("collStats", collection_name, maxTimeMS=COLLECTION_STATS_TIMEOUT_MS)

        collection_size = stats.get("size", 0)  # size in bytes
        row_count = stats.get("count", 0)

        if collection_size == 0 or row_count == 0:
            return None

        # Calculate partition count based on size
        partition_count = max(1, math.ceil(collection_size / partition_size_bytes))

        # Cap at reasonable limit
        partition_count = min(partition_count, 100)

        partition_size = math.ceil(row_count / partition_count)

        return PartitionSettings(
            partition_count=partition_count,
            partition_size=partition_size,
        )
    except _UNREACHABLE_CLUSTER_ERRORS:
        raise
    except Exception:
        return None


DATABASE_NAME_REQUIRED_ERROR = (
    "Database name is required. Add it to your connection string "
    "(e.g. ...mongodb.net/my_database) or fill in the Database name field."
)


def _parse_connection_string(connection_string: str, database_override: str | None = None) -> dict[str, Any]:
    """Parse MongoDB connection string and extract connection parameters.

    ``database_override`` is the value of the separate "Database name" field. Atlas
    ``mongodb+srv://...`` strings routinely omit the database from the path, so we fall
    back to the override when the string doesn't carry one — an explicit database in the
    connection string still wins.
    """
    from urllib.parse import parse_qs, urlparse

    # TODO require TLS
    # nosemgrep: trailofbits.generic.mongodb-insecure-transport.mongodb-insecure-transport
    # Handle mongodb:// and mongodb+srv:// schemes
    parsed = urlparse(connection_string)

    if parsed.scheme not in ["mongodb", "mongodb+srv"]:
        # TODO require TLS
        # nosemgrep: trailofbits.generic.mongodb-insecure-transport.mongodb-insecure-transport
        raise ValueError("Connection string must start with mongodb:// or mongodb+srv://")

    # Extract basic connection info
    host = parsed.hostname or "localhost"
    port = parsed.port or (27017 if parsed.scheme == "mongodb" else None)
    database = parsed.path.lstrip("/") if parsed.path else None
    if not database and database_override:
        database = database_override.strip() or None
    user = parsed.username
    password = parsed.password

    # Parse query parameters
    query_params = parse_qs(parsed.query)

    # Extract common parameters
    auth_source = query_params.get("authSource", ["admin"])[0]
    direct_connection = query_params.get("directConnection", ["false"])[0].lower() in ["true", "1"]
    tls = query_params.get("tls", ["false"])[0].lower() in ["true", "1"]
    ssl = query_params.get("ssl", ["false"])[0].lower() in ["true", "1"]

    # TLS can be specified as either tls or ssl
    use_tls = tls or ssl

    return {
        "host": host,
        "port": port,
        "database": database,
        "user": user,
        "password": password,
        "auth_source": auth_source,
        "direct_connection": direct_connection,
        "tls": use_tls,
        "connection_string": connection_string,
        "is_srv": parsed.scheme == "mongodb+srv",
    }


# Plain LDH labels only: dnspython reads escapes such as `\.` inside a label, so a looser
# suffix check could send the lookup to a name outside mongodb.net.
_ATLAS_HOST_PATTERN = re.compile(r"(?:[a-z0-9-]+\.)+mongodb\.net", re.IGNORECASE)
_SRV_PROBE_TIMEOUT_SECONDS = 5


def is_atlas_srv_name(host: str) -> bool:
    """Whether `host` is an Atlas cluster's SRV name, which only an SRV connection string can use.

    Atlas publishes only SRV and TXT records for the cluster name (cluster0.abcde.mongodb.net),
    so a standard connection string that names it never resolves. Its member hosts have A records.
    """
    if not _ATLAS_HOST_PATTERN.fullmatch(host):
        return False
    try:
        dns.resolver.resolve(f"_mongodb._tcp.{host}", "SRV", lifetime=_SRV_PROBE_TIMEOUT_SECONDS)
    except dns.exception.DNSException:
        return False
    return True


def _get_schema_from_query(collection: Collection) -> list[tuple[str, str]]:
    """Infer schema from MongoDB collection using aggregation to get document keys and types."""
    try:
        # Use aggregation pipeline with limit to avoid full collection scan
        pipeline: list[dict[str, Any]] = [
            # Limit documents to avoid scanning entire collection (uses _id index)
            {"$limit": SCHEMA_INFERENCE_LIMIT},
            # Convert each document to an array of key-value pairs
            {"$project": {"arrayofkeyvalue": {"$objectToArray": "$$ROOT"}}},
            # Unwind the array to get individual key-value pairs
            {"$unwind": "$arrayofkeyvalue"},
            # Group by key name and collect unique types
            {
                "$group": {
                    "_id": "$arrayofkeyvalue.k",
                    "types": {"$addToSet": {"$type": "$arrayofkeyvalue.v"}},
                }
            },
        ]

        result = list(collection.aggregate(pipeline, maxTimeMS=SCHEMA_INFERENCE_TIMEOUT_MS))

        if not result:
            return [("_id", "string")]

        schema_info = []
        for field_info in result:
            field_name = field_info["_id"]
            types = field_info["types"]

            # Determine the most appropriate type
            # MongoDB $type returns BSON type names, map them to our type system
            field_type = _determine_field_type_from_bson_types(types)
            schema_info.append((field_name, field_type))

        return schema_info

    except Exception:
        # Fallback to basic schema if aggregation fails
        return [("_id", "string")]


def _determine_field_type_from_bson_types(bson_types: list[str]) -> str:
    # A field sampled across documents can hold several BSON types. This returns one type by walking
    # the fixed precedence list below and taking the first present, not a type that fits every
    # observed value: a field mixing int and string resolves to integer, because int outranks string.
    type_priority = {
        "objectId": "string",
        "string": "string",
        "int": "integer",
        "long": "integer",
        "double": "double",
        "decimal": "double",
        "bool": "boolean",
        "date": "timestamp",
        "timestamp": "timestamp",
        "object": "object",
        "array": "array",
        "null": "string",
    }

    # Find the highest priority type
    for bson_type in [
        "objectId",
        "timestamp",
        "date",
        "double",
        "decimal",
        "long",
        "int",
        "bool",
        "array",
        "object",
        "string",
    ]:
        if bson_type in bson_types:
            return type_priority.get(bson_type, "string")

    return "string"


# MongoDB reserves the `system.*` namespace for internal collections (system.keys,
# system.views, system.profile, ...). They're never user data and reads against them fail with
# an "Unauthorized" OperationFailure, so they must never be offered for import.
_RESERVED_COLLECTION_PREFIX = "system."


def _list_importable_collection_names(db: Database) -> list[str]:
    return [
        name
        for name in db.list_collection_names(authorizedCollections=True)
        if not name.startswith(_RESERVED_COLLECTION_PREFIX)
    ]


def get_schemas(
    config: MongoDBSourceConfig, team_id: int, names: list[str] | None = None, tls_ca_file: str | None = None
) -> dict[str, list[tuple[str, str]]]:
    """Get all collections from MongoDB source database to sync."""

    connection_params = _parse_connection_string(config.connection_string, config.database_name)

    with mongo_client(config.connection_string, team_id=team_id, tls_ca_file=tls_ca_file) as client:
        if not connection_params["database"]:
            raise ValueError(DATABASE_NAME_REQUIRED_ERROR)

        db = client[connection_params["database"]]
        schema_list: dict[str, list[tuple[str, str]]] = collections.defaultdict(list)

        # Get collection names
        collection_names = _list_importable_collection_names(db)

        if names is not None:
            names_set = set(names)
            collection_names = [n for n in collection_names if n in names_set]

        if not collection_names:
            return schema_list

        with ThreadPoolExecutor(max_workers=min(len(collection_names), 4)) as executor:
            results = executor.map(
                _get_schema_from_query, [db[collection_name] for collection_name in collection_names]
            )
            for collection_name, schema_info in zip(collection_names, results):
                schema_list[collection_name].extend(schema_info)

    return schema_list


def get_collection_names(config: MongoDBSourceConfig, team_id: int, tls_ca_file: str | None = None) -> list[str]:
    connection_params = _parse_connection_string(config.connection_string, config.database_name)
    with mongo_client(config.connection_string, team_id=team_id, tls_ca_file=tls_ca_file) as client:
        if not connection_params["database"]:
            raise ValueError(DATABASE_NAME_REQUIRED_ERROR)
        db = client[connection_params["database"]]
        return _list_importable_collection_names(db)


def _get_primary_keys(collection: Collection, collection_name: str) -> list[str] | None:
    # MongoDB always has _id as primary key
    return ["_id"]


def _get_avg_document_size(collection: Collection, logger: FilteringBoundLogger) -> int | None:
    """Average BSON document size in bytes from collStats, used to size the extraction chunk.

    Returns None if unavailable (permissions, sharded stats, etc.) — the caller falls back to the
    default chunk size. Never raises: chunk sizing is best-effort tuning, not correctness.
    """
    try:
        stats = collection.database.command("collStats", collection.name, maxTimeMS=COLLECTION_STATS_TIMEOUT_MS)
        avg_obj_size = stats.get("avgObjSize")
        return int(avg_obj_size) if avg_obj_size else None
    except _UNREACHABLE_CLUSTER_ERRORS:
        raise
    except Exception as e:
        logger.debug(f"MongoDB: could not read collStats avgObjSize ({e}); using default chunk size")
        return None


def _estimate_rows_to_sync(collection: Collection, query: dict[str, Any], logger: FilteringBoundLogger) -> int:
    """Row estimate for a collection whose exact count ran past `ROW_COUNT_TIMEOUT_MS`.

    The collection metadata holds a document count that costs no scan, but it counts the whole
    collection, so it stands in only for an unfiltered read. A filtered read, and a view, which has
    no such metadata, report 0. That is what a failed count reports too.
    """
    if not query:
        try:
            estimate = collection.estimated_document_count(maxTimeMS=COLLECTION_STATS_TIMEOUT_MS)
            logger.debug(f"_get_rows_to_sync: count timed out, using estimate rows_to_sync={estimate}")
            return estimate
        except _UNREACHABLE_CLUSTER_ERRORS:
            raise
        except PyMongoError as e:
            logger.debug(f"_get_rows_to_sync: count timed out and no estimate is available ({e})")
    logger.warning(f"_get_rows_to_sync: the count did not finish in {ROW_COUNT_TIMEOUT_MS} ms. Using 0 as rows to sync")
    return 0


def _serves_range_and_sort(spec: dict[str, Any], incremental_field: str) -> bool:
    """Whether the planner can serve `field > x` ordered by `field` from this index.

    A hashed, text or geo index serves neither the range nor the sort, a partial index serves them
    only for a query that implies its filter, which the cap query does not, and the planner ignores
    a hidden index entirely. The field has to come first: a compound index that only holds it later
    cannot order by it on its own.
    """
    field, direction = spec["key"][0]
    return (
        field == incremental_field
        and direction in (ASCENDING, DESCENDING)
        and "partialFilterExpression" not in spec
        and not spec.get("hidden")
    )


def _read_upper_bound(
    collection: Collection, query: dict[str, Any], incremental_field: str, logger: FilteringBoundLogger
) -> Any | None:
    """The newest incremental value when the read starts, or None to leave the read uncapped.

    The read is in `_id` order, and the watermark it stores is the newest value it read anywhere.
    An update to a document the cursor already passed can get a value below that watermark, and no
    later run reads it. With the read capped here, such an update lands above the cap and the
    watermark, so the next run reads it.
    """
    try:
        indexed = any(
            _serves_range_and_sort(spec, incremental_field) for spec in collection.index_information().values()
        )
        if not indexed:
            logger.debug(f"MongoDB: no usable index on {incremental_field}, so the cap lookup scans the collection")
        newest = collection.find_one(
            query,
            {incremental_field: 1},
            sort=[(incremental_field, DESCENDING)],
            # Without a usable index the lookup scans the whole collection, as the read after it does.
            # A time limit would leave the read uncapped exactly where the cap is most needed.
            max_time_ms=COLLECTION_STATS_TIMEOUT_MS if indexed else None,
        )
    except _UNREACHABLE_CLUSTER_ERRORS:
        raise
    except PyMongoError as e:
        logger.warning(f"MongoDB: could not read the newest {incremental_field} ({e}), so the read is not capped")
        return None
    if newest is None:
        # Nothing matches yet. Capping at the lower bound reads nothing, so a document written during
        # the read waits for the next run, as it does when the read is capped.
        lower_bound = query[incremental_field]
        return lower_bound["$gt"] if "$gt" in lower_bound else lower_bound["$gte"]
    return newest.get(incremental_field)


def _get_rows_to_sync(collection: Collection, query: dict[str, Any], logger: FilteringBoundLogger) -> int:
    try:
        rows_to_sync = collection.count_documents(query, maxTimeMS=ROW_COUNT_TIMEOUT_MS)
        logger.debug(f"_get_rows_to_sync: rows_to_sync={rows_to_sync}")
        return rows_to_sync
    except _UNREACHABLE_CLUSTER_ERRORS:
        raise
    except ExecutionTimeout:
        return _estimate_rows_to_sync(collection, query, logger)
    except PyMongoError as e:
        # rows_to_sync is only a progress estimate, so a failed count degrades to 0
        # rather than failing the sync. Connectivity/auth failures here are expected
        # operational errors — the real data read fails and is classified by
        # get_non_retryable_errors — so log and move on instead of flooding error
        # tracking with non-actionable noise.
        logger.warning(f"_get_rows_to_sync: could not count documents ({e}). Using 0 as rows to sync")
        return 0
    except Exception as e:
        # Unexpected, non-PyMongo error — surface it so genuine bugs aren't hidden.
        logger.debug(f"_get_rows_to_sync: Error: {e}. Using 0 as rows to sync", exc_info=e)
        capture_exception(e)
        return 0


# Several MongoDB-compatible backends reject no_cursor_timeout instead of honoring it: Atlas
# free/shared/flex tiers ("noTimeout cursors are disallowed in this atlas tier", code 8000), a
# collection that is really a view (MongoDB rewrites the find() into an aggregate(), where the
# option isn't valid, code 9), and AWS DocumentDB / Azure Cosmos DB's Mongo API ("Field
# 'noCursorTimeout' is currently not supported", code 303). Matching the option name rather than
# each backend's phrasing covers backends we haven't seen yet while keeping the fallback narrow —
# only an error about the option we passed can trigger it. Substrings, because the full errors also
# carry volatile clusterTime/signature payloads.
_NO_CURSOR_TIMEOUT_UNSUPPORTED_MARKERS = ("notimeout cursors are disallowed", "nocursortimeout")


def _is_no_cursor_timeout_unsupported(error: OperationFailure) -> bool:
    message = str(error).lower()
    return any(marker in message for marker in _NO_CURSOR_TIMEOUT_UNSUPPORTED_MARKERS)


# A find() against a MongoDB view returns the view pipeline's output, which has no `_id` when the
# pipeline drops it (a $group on another key, a $project that excludes `_id`). The importer keys
# every collection on `_id`: primary key, incremental cursor, and Delta merge dedup all read it, so
# an `_id`-less document can't be synced and retrying never recovers. Raise this instead of the bare
# `doc["_id"]` KeyError, and match it in the source's get_non_retryable_errors.
MONGO_DOCUMENT_MISSING_ID_ERROR = (
    "PostHog couldn't import this MongoDB collection because one of its documents has no _id field. "
    "PostHog uses _id as the primary key for every collection. This usually means the collection is a "
    "view whose pipeline removes _id. Sync the underlying collection instead, or add _id to the view."
)

# A cluster signs every command reply with a cluster-time HMAC, keyed off a key document the config
# servers rotate. While a rotation is in flight, a command fails with OperationFailure code 211
# (KeyNotFound), and the cluster clears that on its own. Match the code rather than the message,
# whose key id and cluster time vary per occurrence, and raise our own text instead: pymongo's
# str() appends the whole server response. The source's get_retryable_errors matches this phrase to
# keep the occurrence out of error tracking.
_KEY_NOT_FOUND_ERROR_CODE = 211

MONGO_KEYS_UNAVAILABLE_ERROR = (
    "PostHog couldn't read this MongoDB collection because the cluster's signing keys were briefly "
    "unavailable. This clears by itself, and the sync will run again automatically."
)

# MongoDB OperationFailure code 50 (MaxTimeMSExpired / pymongo's ExecutionTimeout): the server killed
# a getMore because it ran past an execution time limit. We never set maxTimeMS ourselves on this
# query, so this is the limit enforced by the cluster itself — notably Atlas free/shared/flex tiers,
# which cap total operation time regardless of client options (the same tiers already special-cased
# above for rejecting no_cursor_timeout). The cursor is _id-ordered, so last_id is a safe resume point
# exactly as for CursorNotFound; a getMore killed before yielding anything would hit the identical
# limit on retry, so that case re-raises instead of looping forever.
_EXECUTION_TIMEOUT_ERROR_CODE = 50


@frozen
class MongoResumeConfig:
    """Checkpoint of a read: the `_id` of the last document handed to the pipeline, and the cap of
    an incremental read, so every attempt of the run reads with the same filter.

    The values are canonical MongoDB Extended JSON. Plain JSON has no ObjectId, UUID, date or
    Decimal128, and the resume manager writes `str()` of a value it cannot encode, which no later
    attempt can parse. Extended JSON gives back the same BSON type and value, so `$gt` compares it
    the way the server compared the original.
    """

    last_id: str
    upper_bound: str | None = None


# UNSPECIFIED keeps every binary `_id` a `Binary` of its own subtype on decode. A representation
# that turns subtype 3 into `uuid.UUID` would re-encode it as subtype 4, and MongoDB orders binary
# values by subtype, so the seek would skip every remaining subtype 3 `_id`.
_RESUME_ID_JSON_OPTIONS = JSONOptions(
    json_mode=JSONMode.CANONICAL,
    uuid_representation=UuidRepresentation.UNSPECIFIED,
    datetime_conversion=DatetimeConversion.DATETIME_AUTO,
    tz_aware=False,
)

# MongoDB orders values of different BSON types by type bracket first, in this order, and a `$gt`
# only matches values in the bracket of its operand. A seek past a checkpoint therefore also matches
# every bracket that sorts after it, or a collection with mixed `_id` types loses those documents.
_ID_TYPE_BRACKETS: tuple[tuple[str, ...], ...] = (
    ("int", "long", "double", "decimal"),
    ("string", "symbol"),
    ("object",),
    ("binData",),
    ("objectId",),
    ("bool",),
    ("date",),
    ("timestamp",),
    ("regex", "dbPointer", "javascript", "javascriptWithScope", "maxKey"),
)


def _id_type_bracket(value: Any) -> int | None:
    """Index into `_ID_TYPE_BRACKETS` for a decoded `_id`, or None when no seek can start from it."""
    # bool subclasses int, so it must be checked before the numbers.
    if isinstance(value, bool):
        return 5
    if isinstance(value, float):
        # NaN sorts below every number, but `$gt: NaN` matches none of them.
        return None if math.isnan(value) else 0
    if isinstance(value, Decimal128):
        return None if value.to_decimal().is_nan() else 0
    if isinstance(value, int):
        return 0
    # Code subclasses str, but JavaScript values do not have a safe same-bracket seek.
    if isinstance(value, Code):
        return None
    if isinstance(value, str):
        return 1
    if isinstance(value, Mapping | DBRef):
        return 2
    # Binary subclasses bytes. The client decodes subtype 4 to uuid.UUID.
    if isinstance(value, bytes | uuid.UUID):
        return 3
    if isinstance(value, ObjectId):
        return 4
    if isinstance(value, datetime.datetime | DatetimeMS):
        return 6
    if isinstance(value, Timestamp):
        return 7
    # null, MinKey, MaxKey and the code types. The first three hold at most one document each
    # because `_id` is unique, and nothing is lost when a run cannot resume from them.
    return None


def _to_exact_bson(value: Any) -> Any:
    # The read client decodes subtype 4 to uuid.UUID. Turn it back into the stored bytes so the
    # checkpoint does not depend on a UUID representation.
    if isinstance(value, uuid.UUID):
        return Binary.from_uuid(value)
    if isinstance(value, Mapping):
        return {key: _to_exact_bson(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_to_exact_bson(item) for item in value]
    return value


def _encode_bson_value(value: Any) -> str | None:
    try:
        return json_util.dumps(_to_exact_bson(value), json_options=_RESUME_ID_JSON_OPTIONS)
    except (TypeError, ValueError):
        return None


def encode_resume_id(value: Any) -> str | None:
    """Extended JSON for a document `_id`, or None when a resumed read cannot seek past it."""
    if _id_type_bracket(value) is None:
        return None
    return _encode_bson_value(value)


def _decode_bson_value(encoded: str) -> Any:
    return json_util.loads(encoded, json_options=_RESUME_ID_JSON_OPTIONS)


def decode_resume_id(encoded: str) -> Any:
    return _decode_bson_value(encoded)


def _id_seek_filter(last_id: Any) -> dict[str, Any]:
    """Match every document whose `_id` sorts after `last_id` in MongoDB's cross-type order."""
    bracket = _id_type_bracket(last_id)
    if bracket is None:
        raise ValueError(f"Cannot seek past an _id of type {type(last_id).__name__}")
    later_types = [alias for aliases in _ID_TYPE_BRACKETS[bracket + 1 :] for alias in aliases]
    return {"$or": [{"_id": {"$gt": last_id}}, {"_id": {"$type": later_types}}]}


def mongo_source(
    connection_string: str,
    collection_name: str,
    logger: FilteringBoundLogger,
    team_id: int,
    should_use_incremental_field: bool,
    db_incremental_field_last_value: Optional[Any],
    incremental_field: Optional[str] = None,
    incremental_field_type: Optional[IncrementalFieldType] = None,
    database_name: Optional[str] = None,
    resumable_source_manager: ResumableSourceManager[MongoResumeConfig] | None = None,
    tls_ca_file: str | None = None,
) -> SourceResponse:
    connection_params = _parse_connection_string(connection_string, database_name)

    # The read is sorted by `_id`, so every document before the checkpoint was already handed on as
    # long as the filter is the same on every attempt. A full refresh has no filter. A first
    # incremental or append sync filters on the initial watermark, which no attempt moves. A later
    # incremental read restarts from its stored watermark instead.
    resumes_by_id = not should_use_incremental_field or db_incremental_field_last_value is None
    resume_manager = resumable_source_manager if resumes_by_id else None

    if not connection_params["database"]:
        raise ValueError(DATABASE_NAME_REQUIRED_ERROR)

    # Create MongoDB client
    with mongo_client(connection_string, team_id=team_id, tls_ca_file=tls_ca_file) as client:
        db = client[connection_params["database"]]
        collection = db[collection_name]

        query = _build_query(
            should_use_incremental_field,
            incremental_field,
            incremental_field_type,
            db_incremental_field_last_value,
        )

        # Get collection metadata
        primary_keys = _get_primary_keys(collection, collection_name)
        partition_settings = (
            _get_partition_settings(collection, collection_name) if should_use_incremental_field else None
        )
        rows_to_sync = _get_rows_to_sync(collection, query, logger)
        avg_obj_size = _get_avg_document_size(collection, logger)

    # Bound the extraction chunk to the collection's document size so large documents don't OOM the
    # source->Arrow conversion (the merge is never reached for such collections).
    chunk_size = _adaptive_chunk_size(avg_obj_size)
    logger.debug(f"MongoDB: chunk_size={chunk_size} rows (avg_obj_size={avg_obj_size}, rows_to_sync={rows_to_sync})")

    def get_rows() -> Iterator[dict[str, Any]]:
        # New connection for data reading
        with mongo_client(connection_string, team_id=team_id, tls_ca_file=tls_ca_file) as read_client:
            read_db = read_client[connection_params["database"]]
            read_collection = read_db[collection_name]

            query = _build_query(
                should_use_incremental_field,
                incremental_field,
                incremental_field_type,
                db_incremental_field_last_value,
            )

            state = resume_manager.load_state() if resume_manager is not None and resume_manager.can_resume() else None
            seek: dict[str, Any] | None = None
            upper_bound: Any = None
            encoded_bound: str | None = None
            if resume_manager is not None and state is not None:
                try:
                    resume_after = decode_resume_id(state.last_id)
                    seek = _id_seek_filter(resume_after)
                    # A new bound would change the filter, and the documents before the checkpoint
                    # were read with the old one.
                    encoded_bound = state.upper_bound
                    upper_bound = None if encoded_bound is None else _decode_bson_value(encoded_bound)
                except Exception:
                    # This attempt already counts as a resume, so it cannot fall back to a
                    # fresh read. Clearing the state lets the next attempt start one.
                    resume_manager.clear_state()
                    raise
                logger.debug(
                    f"MongoDB: resuming collection={collection_name} after _id type={type(resume_after).__name__}"
                )
            elif should_use_incremental_field and incremental_field is not None:
                upper_bound = _read_upper_bound(read_collection, query, incremental_field, logger)
                encoded_bound = None if upper_bound is None else _encode_bson_value(upper_bound)
                if encoded_bound is None:
                    upper_bound = None

            if upper_bound is not None:
                query = _build_query(
                    should_use_incremental_field,
                    incremental_field,
                    incremental_field_type,
                    db_incremental_field_last_value,
                    upper_bound,
                )
            if seek is not None:
                query = {"$and": [query, seek]} if query else seek

            # Set when the resume state was cleared for an `_id` that cannot be a checkpoint, so a
            # run of such documents costs one Redis delete and not one per document.
            resume_state_cleared = False
            last_id: Any = None

            def open_resumable_cursor() -> Cursor[Any]:
                # Sorting by _id makes the read order deterministic, which is what lets an expired
                # cursor be reopened after the last document we saw. _id is always uniquely indexed,
                # so this is an index scan rather than a blocking sort.
                clauses = [clause for clause in (query, {} if last_id is None else {"_id": {"$gt": last_id}}) if clause]
                if not clauses:
                    resume_query: dict[str, Any] = {}
                elif len(clauses) == 1:
                    resume_query = clauses[0]
                else:
                    resume_query = {"$and": clauses}
                return read_collection.find(resume_query, batch_size=chunk_size).sort("_id", ASCENDING)

            # Between chunks, the pipeline writes/merges the accumulated Arrow table before pulling
            # more rows, which can pause consumption of this cursor well past MongoDB's default
            # 10-minute idle-cursor timeout — the server then kills it, and the next getMore raises
            # CursorNotFound. no_cursor_timeout disables that server-side expiry; we close the cursor
            # explicitly in the finally block below so it doesn't linger on the server instead.
            # Sorting by _id makes last_id a safe resume point for any CursorNotFound, whether
            # the server-side timeout fired or the cursor was killed by another server-side event
            # (primary election, Atlas maintenance, admin killCursors).
            cursor = read_collection.find(query, batch_size=chunk_size, no_cursor_timeout=True).sort("_id", ASCENDING)
            rows_since_cursor_opened = 0

            try:
                while True:
                    try:
                        for doc in cursor:
                            if "_id" not in doc:
                                raise ValueError(MONGO_DOCUMENT_MISSING_ID_ERROR)
                            last_id = doc["_id"]
                            rows_since_cursor_opened += 1

                            # Convert BSON types (ObjectId, Binary, UUID, DatetimeMS) to SQL-safe
                            # values. _process_doc_with_field_logging logs the offending field name
                            # before re-raising, so any exception here fails the sync with precise
                            # diagnostic context rather than silently dropping rows.
                            processed_doc = _process_doc_with_field_logging(doc, collection_name, logger)

                            # Stringify _id so it's always a scalar string downstream,
                            # regardless of BSON type (ObjectId, UUID Binary, numeric, etc.).
                            result: dict[str, Any] = {
                                "_id": str(processed_doc["_id"]),
                            }
                            # extract incremental field from the document if it exists
                            if incremental_field:
                                incremental_value = processed_doc.get(incremental_field, None)
                                if incremental_value is None:
                                    continue
                                result[incremental_field] = incremental_value

                            result["data"] = processed_doc

                            if resume_manager is not None:
                                # Staged before the yield, so the pipeline commits this `_id` only
                                # after it writes the batch that holds this document.
                                encoded_id = encode_resume_id(last_id)
                                if encoded_id is not None:
                                    resume_manager.save_state(
                                        MongoResumeConfig(last_id=encoded_id, upper_bound=encoded_bound)
                                    )
                                    resume_state_cleared = False
                                elif not resume_state_cleared:
                                    # An older checkpoint would re-read the rows written since it,
                                    # so a retry restarts from the first document instead.
                                    resume_manager.clear_state()
                                    resume_state_cleared = True

                            yield result
                        return
                    except CursorNotFound:
                        # Both reads (initial and resumable) are _id-ordered, so last_id is always
                        # a safe resume point. A cursor killed before yielding anything has no safe
                        # resume point — re-raise so Temporal retries the whole activity.
                        if rows_since_cursor_opened == 0:
                            raise
                        logger.debug(
                            f"MongoDB: cursor killed for collection={collection_name}; "
                            f"resuming after _id type={type(last_id).__name__}"
                        )
                        cursor.close()
                        cursor = open_resumable_cursor()
                        rows_since_cursor_opened = 0
                    except OperationFailure as e:
                        if e.code == _KEY_NOT_FOUND_ERROR_CODE:
                            raise OperationFailure(MONGO_KEYS_UNAVAILABLE_ERROR, e.code) from e
                        if e.code == _EXECUTION_TIMEOUT_ERROR_CODE:
                            if rows_since_cursor_opened == 0:
                                raise
                            logger.debug(
                                f"MongoDB: operation exceeded time limit for collection={collection_name}; "
                                f"resuming after _id type={type(last_id).__name__}"
                            )
                            cursor.close()
                            cursor = open_resumable_cursor()
                            rows_since_cursor_opened = 0
                            continue

                        # The option is rejected when the cursor is opened, before any document is
                        # yielded, so retrying without it can't duplicate rows. The tradeoff is that
                        # the server-side idle timeout applies again — hence the CursorNotFound
                        # resume above.
                        if last_id is not None or not _is_no_cursor_timeout_unsupported(e):
                            raise
                        logger.debug(
                            f"MongoDB: no_cursor_timeout disallowed for collection={collection_name}; retrying without it"
                        )
                        cursor.close()
                        cursor = open_resumable_cursor()
                        rows_since_cursor_opened = 0
            finally:
                cursor.close()

    name = NamingConvention.normalize_identifier(collection_name)

    return SourceResponse(
        name=name,
        items=get_rows,
        primary_keys=primary_keys,
        partition_count=partition_settings.partition_count if partition_settings else None,
        partition_size=partition_settings.partition_size if partition_settings else None,
        rows_to_sync=rows_to_sync,
        chunk_size=chunk_size,
        chunk_size_bytes=MONGO_CHUNK_SIZE_BYTES,
        supports_resume=resume_manager is not None,
        on_complete=resume_manager.clear_state if resume_manager is not None else None,
        # The read is in `_id` order, because the cursor reopens after the last `_id`. A row with a
        # lower incremental value can thus follow a higher one.
        sort_mode=None,
    )
