import uuid
import base64
import socket
import datetime
import threading
import contextlib
from collections.abc import Callable, Iterable, Iterator
from typing import Any, cast

import pytest
from unittest.mock import MagicMock, patch

from django.test import SimpleTestCase, override_settings

import bson
import certifi
from bson import Binary, DatetimeMS, Decimal128, Int64, ObjectId, Timestamp
from bson.binary import UUID_SUBTYPE, UuidRepresentation
from bson.code import Code
from bson.codec_options import CodecOptions
from bson.max_key import MaxKey
from bson.min_key import MinKey
from parameterized import parameterized
from pymongo import DESCENDING, MongoClient, pool_shared
from pymongo.errors import (
    ConfigurationError,
    CursorNotFound,
    ExecutionTimeout,
    InvalidURI,
    OperationFailure,
    ServerSelectionTimeoutError,
)
from pymongo.hello import Hello
from pymongo.server_description import ServerDescription

from posthog.test.waiting import wait_until

from products.warehouse_sources.backend.temporal.data_imports.external_data_job import Any_Source_Errors
from products.warehouse_sources.backend.temporal.data_imports.pipelines.core.consts import DEFAULT_CHUNK_SIZE
from products.warehouse_sources.backend.temporal.data_imports.sources.common.base import error_message_matches
from products.warehouse_sources.backend.temporal.data_imports.sources.common.mixins import (
    DATABASE_HOST_NOT_ALLOWED_ERROR,
    HostNotAllowedError,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.common.resumable import ResumableSourceManager
from products.warehouse_sources.backend.temporal.data_imports.sources.generated_configs.mongodb import (
    MongoDBSourceConfig,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.mongodb.mongo import (
    COLLECTION_STATS_TIMEOUT_MS,
    CONNECT_TIMEOUT_MS,
    MONGO_DOCUMENT_MISSING_ID_ERROR,
    MONGO_KEYS_UNAVAILABLE_ERROR,
    MONGO_MAX_CHUNK_ROWS,
    MONGO_MIN_CHUNK_ROWS,
    SERVER_SELECTION_TIMEOUT_MS,
    SOCKET_TIMEOUT_MS,
    MongoResumeConfig,
    UnsupportedConnectionOptionError,
    _adaptive_chunk_size,
    _build_query,
    _get_avg_document_size,
    _get_partition_settings,
    _get_rows_to_sync,
    _id_seek_filter,
    _list_importable_collection_names,
    _make_safe_server_selector,
    _OutboundHostPolicy,
    _process_doc_with_field_logging,
    _process_nested_value,
    _read_upper_bound,
    decode_resume_id,
    encode_resume_id,
    get_index_keys,
    get_index_keys_by_collection,
    get_server_metadata,
    mongo_client,
    mongo_source,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.mongodb.source import MongoDBSource
from products.warehouse_sources.backend.types import IncrementalFieldType


class TestSafeServerSelector(SimpleTestCase):
    @override_settings(CLOUD_DEPLOYMENT="US")
    def test_filters_out_servers_with_internal_ips(self):
        selector = _make_safe_server_selector(team_id=999)
        servers = [
            ServerDescription(("10.0.0.1", 27017)),
            ServerDescription(("8.8.8.8", 27017)),
        ]

        result = selector(servers)

        assert len(result) == 1
        assert result[0].address == ("8.8.8.8", 27017)

    @override_settings(CLOUD_DEPLOYMENT="US")
    def test_raises_when_all_servers_internal(self):
        # Returning an empty selection would let pymongo time out with the same text a cluster
        # outage produces, which is classified retryable — so the schedule would keep probing a
        # host the policy already refused. The raised error disables the sync instead.
        selector = _make_safe_server_selector(team_id=999)
        servers = [
            ServerDescription(("10.0.0.1", 27017)),
            ServerDescription(("192.168.1.1", 27017)),
        ]

        with pytest.raises(HostNotAllowedError) as excinfo:
            selector(servers)

        assert DATABASE_HOST_NOT_ALLOWED_ERROR in str(excinfo.value)

    @override_settings(CLOUD_DEPLOYMENT="US")
    def test_allows_all_public_servers(self):
        selector = _make_safe_server_selector(team_id=999)
        servers = [
            ServerDescription(("8.8.8.8", 27017)),
            ServerDescription(("1.1.1.1", 27017)),
        ]

        result = selector(servers)

        assert len(result) == 2

    @parameterized.expand(
        [
            ("loopback", "127.0.0.1"),
            ("link_local_imds", "169.254.169.254"),
            ("private_172", "172.16.0.1"),
        ]
    )
    @override_settings(CLOUD_DEPLOYMENT="US")
    def test_blocks_various_internal_addresses(self, _name: str, host: str):
        selector = _make_safe_server_selector(team_id=999)
        servers = [ServerDescription((host, 27017))]

        with pytest.raises(HostNotAllowedError):
            selector(servers)

    @override_settings(CLOUD_DEPLOYMENT="US")
    def test_whitelisted_team_allows_internal_ips(self):
        selector = _make_safe_server_selector(team_id=2)
        servers = [ServerDescription(("10.0.0.1", 27017))]

        result = selector(servers)

        assert len(result) == 1

    @patch(
        "products.warehouse_sources.backend.temporal.data_imports.sources.common.mixins.is_cloud", return_value=False
    )
    def test_self_hosted_allows_internal_ips(self, _mock_is_cloud):
        selector = _make_safe_server_selector(team_id=999)
        servers = [ServerDescription(("10.0.0.1", 27017))]

        result = selector(servers)

        assert len(result) == 1

    @parameterized.expand(
        [
            ("direct_connection", "mongodb://user:pw@127.0.0.1:1/db?tls=true&directConnection=true", ""),
            ("lone_host", "mongodb://user:pw@127.0.0.1:1/db?tls=true", ""),
            ("lone_host_repeated", "mongodb://user:pw@127.0.0.1:1,127.0.0.1:1/db?tls=true", ""),
            ("load_balanced_from_dns", "mongodb+srv://user:pw@cluster0.example.com/db", "loadBalanced=true"),
        ]
    )
    @override_settings(CLOUD_DEPLOYMENT="US")
    def test_client_refuses_an_internal_host_the_selector_never_sees(self, _name, connection_string, txt_options):
        resolver = MagicMock()
        resolver.return_value.get_hosts.return_value = [("127.0.0.1", 1)]
        resolver.return_value.get_options.return_value = txt_options
        with (
            patch("pymongo.synchronous.uri_parser._SrvResolver", resolver),
            patch(f"{_MONGO_MODULE}.MongoClient") as client_class,
        ):
            with pytest.raises(HostNotAllowedError):
                with mongo_client(connection_string, team_id=999):
                    pass

        # The client would start a monitor that dials the seed, so the refusal has to come first.
        client_class.assert_not_called()

    @override_settings(CLOUD_DEPLOYMENT="US")
    def test_monitors_of_a_client_never_open_a_socket_to_a_forbidden_address(self):
        with mongo_client("mongodb://user:pw@127.0.0.1:1,127.0.0.1:2/db?tls=true", team_id=999) as client:
            wait_until(
                lambda: all(
                    isinstance(description.error, HostNotAllowedError)
                    for description in client.topology_description.server_descriptions().values()
                ),
                message="the monitors never reported the host refusal",
            )

    @override_settings(CLOUD_DEPLOYMENT="US")
    def test_pymongo_socket_path_refuses_a_forbidden_address_before_connecting(self):
        with socket.create_server(("127.0.0.1", 0)) as server:
            server.setblocking(False)
            port = server.getsockname()[1]
            client: MongoClient = MongoClient(
                f"mongodb://localhost:{port}/?tls=true", connect=False, event_listeners=[_OutboundHostPolicy(999)]
            )
            try:
                with pytest.raises(HostNotAllowedError):
                    pool_shared._configured_socket_interface(("localhost", port), client.options.pool_options)
            finally:
                client.close()

            with pytest.raises(BlockingIOError):
                server.accept()

    @patch(
        "products.warehouse_sources.backend.temporal.data_imports.sources.common.mixins.is_cloud", return_value=False
    )
    def test_socket_connects_to_the_address_that_was_checked(self, _mock_is_cloud):
        real_getaddrinfo = socket.getaddrinfo
        # The second lookup of the name answers with an address nothing listens on, so a socket
        # that resolved the name again would fail to connect.
        answers = iter(["127.0.0.1", "::1"])

        def rebinding_getaddrinfo(host: str, *args: Any, **kwargs: Any) -> Any:
            return real_getaddrinfo(next(answers) if host == "db.example.com" else host, *args, **kwargs)

        with socket.create_server(("127.0.0.1", 0)) as server:
            port = server.getsockname()[1]
            client: MongoClient = MongoClient(
                f"mongodb://localhost:{port}/?tls=true", connect=False, event_listeners=[_OutboundHostPolicy(999)]
            )
            try:
                with patch("socket.getaddrinfo", rebinding_getaddrinfo):
                    connection = pool_shared._create_connection(("db.example.com", port), client.options.pool_options)
            finally:
                client.close()

            with connection:
                assert connection.getpeername() == ("127.0.0.1", port)

    @override_settings(CLOUD_DEPLOYMENT="US")
    def test_socket_path_refuses_an_out_of_band_domain_without_looking_it_up(self):
        client: MongoClient = MongoClient(
            "mongodb://db.example.com/?tls=true", connect=False, event_listeners=[_OutboundHostPolicy(999)]
        )
        try:
            with patch("socket.getaddrinfo") as getaddrinfo, pytest.raises(HostNotAllowedError):
                pool_shared._create_connection(("db.oast.fun", 27017), client.options.pool_options)
        finally:
            client.close()

        getaddrinfo.assert_not_called()

    # pymongo refuses a percent-encoded host name with InvalidURI, before the out-of-band check runs.
    @parameterized.expand(
        [
            ("plain", "mongodb+srv://user:pw@cluster.oast.fun/db", HostNotAllowedError),
            ("percent_encoded", "mongodb+srv://user:pw@cluster.oast%2efun/db", InvalidURI),
            ("fragment_delimiter_in_the_password", "mongodb+srv://user:p#x@cluster.oast.fun/db", HostNotAllowedError),
            ("percent_encoded_slash", "mongodb+srv://user:pw@x%2Fy.cluster.oast.fun/db", InvalidURI),
            ("percent_encoded_at_sign", "mongodb+srv://user:pw@x%40y.cluster.oast.fun/db", InvalidURI),
        ]
    )
    @override_settings(CLOUD_DEPLOYMENT="US")
    def test_client_refuses_an_out_of_band_srv_name_without_looking_it_up(self, _name, connection_string, error):
        resolver = MagicMock()
        with patch("pymongo.synchronous.uri_parser._SrvResolver", resolver), pytest.raises(error):
            with mongo_client(connection_string, team_id=999):
                pass

        resolver.assert_not_called()

    @patch(
        "products.warehouse_sources.backend.temporal.data_imports.sources.common.mixins.is_cloud", return_value=False
    )
    def test_socket_keeps_the_interface_scope_of_a_link_local_address(self, _mock_is_cloud):
        link_local = [(socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("fe80::1", 27017, 0, 3))]
        client: MongoClient = MongoClient(
            "mongodb://db.example.com/?tls=true", connect=False, event_listeners=[_OutboundHostPolicy(999)]
        )
        try:
            with (
                patch("socket.getaddrinfo", return_value=link_local),
                patch(f"{_MONGO_MODULE}._pymongo_create_connection") as dial,
            ):
                pool_shared._create_connection(("db.example.com", 27017), client.options.pool_options)
        finally:
            client.close()

        assert dial.call_args.args[0] == ("fe80::1%3", 27017)

    @patch(
        "products.warehouse_sources.backend.temporal.data_imports.sources.common.mixins.is_cloud", return_value=False
    )
    def test_client_opens_when_the_srv_answer_lists_more_hosts_than_the_event_queue_holds(self, _mock_is_cloud):
        resolver = MagicMock()
        resolver.return_value.get_hosts.return_value = [("127.0.0.1", port) for port in range(1, 102)]
        resolver.return_value.get_options.return_value = ""
        opened = threading.Event()

        def open_client() -> None:
            with mongo_client("mongodb+srv://user:pw@cluster0.example.com/db", team_id=999):
                opened.set()

        with patch("pymongo.synchronous.uri_parser._SrvResolver", resolver):
            thread = threading.Thread(target=open_client, daemon=True)
            thread.start()
            assert opened.wait(timeout=30), "the client never finished opening"
            thread.join(timeout=30)

    def test_client_checks_the_srv_hosts_even_when_the_string_defers_the_lookup(self):
        resolver = MagicMock()
        resolver.return_value.get_hosts.return_value = [("127.0.0.1", 1), ("127.0.0.1", 2)]
        resolver.return_value.get_options.return_value = ""
        with patch("pymongo.synchronous.uri_parser._SrvResolver", resolver):
            with mongo_client("mongodb+srv://user:pw@cluster0.example.com/db?connect=false", team_id=999) as client:
                seeds = sorted(client.topology_description.server_descriptions())

        assert seeds == [("127.0.0.1", 1), ("127.0.0.1", 2)]


class TestProcessNestedValue(SimpleTestCase):
    CANONICAL_UUID_STR = "00000015-af12-f829-04fe-1f5e8f1a5230"
    CANONICAL_UUID = uuid.UUID(CANONICAL_UUID_STR)
    YEAR_ZERO_MS = -62167219200000  # 0000-01-01T00:00:00Z
    FAR_FUTURE_MS = 253_402_300_800_000 * 10  # year > 9999

    def test_binary_legacy_subtype_3_decodes_as_uuid(self):
        # Subtype 4 (standard UUID) is pre-decoded to uuid.UUID by PyMongo's
        # codec and never reaches _convert_binary; only legacy subtype 3 exercises
        # the Binary → UUID branch here.
        binary = Binary(self.CANONICAL_UUID.bytes, 3)
        assert _process_nested_value(binary) == self.CANONICAL_UUID_STR

    @parameterized.expand(
        [
            ("generic_subtype", b"\x00\x01\x02\x03payload", 0),
            # Subtype 4 Binary should not reach _convert_binary in production
            # (codec decodes to uuid.UUID first), but if it does, the wrong-length
            # guard falls back to base64 rather than crashing.
            ("subtype_4_wrong_length", b"\x00\x01\x02", UUID_SUBTYPE),
            ("subtype_4_full_length", b"\x00" * 16, UUID_SUBTYPE),
        ]
    )
    def test_non_decodable_binary_falls_back_to_base64(self, _name: str, raw: bytes, subtype: int):
        binary = Binary(raw, subtype)
        assert _process_nested_value(binary) == base64.b64encode(raw).decode("ascii")

    def test_nested_dict_with_uuid(self):
        value = {
            "user": {
                "_id": self.CANONICAL_UUID,
                "name": "Alice",
            },
        }

        result = _process_nested_value(value)

        assert result == {
            "user": {
                "_id": self.CANONICAL_UUID_STR,
                "name": "Alice",
            }
        }

    @parameterized.expand(
        [
            ("int", 42),
            ("string", "hello"),
            ("none", None),
            ("bool_true", True),
            ("bool_false", False),
            ("float", 3.14),
        ]
    )
    def test_plain_values_pass_through(self, _name: str, value):
        assert _process_nested_value(value) == value

    def test_never_produces_bytes_repr(self):
        # Regression: UUID must never leak as b'\x...' repr downstream.
        result = _process_nested_value(self.CANONICAL_UUID)

        assert isinstance(result, str)
        assert not result.startswith("b'")
        assert "\\x" not in result

    @parameterized.expand(
        [
            ("year_zero", YEAR_ZERO_MS),
            ("far_future", FAR_FUTURE_MS),
        ]
    )
    def test_datetime_ms_out_of_range_becomes_none(self, _name: str, ms: int):
        assert _process_nested_value(DatetimeMS(ms)) is None


class TestProcessDocWithFieldLogging(SimpleTestCase):
    def _logger(self) -> MagicMock:
        return MagicMock()

    def test_failed_field_reraises_and_logs_field_name(self):
        logger = self._logger()

        class BadDict(dict):
            def items(self):
                raise RuntimeError("synthetic items() failure")

        doc = {"_id": "abc", "good": "value", "bad_field": BadDict()}

        # Must re-raise so the sync fails fast rather than silently nulling data.
        with self.assertRaises(RuntimeError):
            _process_doc_with_field_logging(doc, "users", logger)

        logger.exception.assert_called_once()
        log_msg = logger.exception.call_args[0][0]
        assert "bad_field" in log_msg
        assert "users" in log_msg
        assert "_id=abc" in log_msg

    def test_failure_points_at_first_failing_field(self):
        logger = self._logger()

        class BadList(list):
            def __iter__(self):
                raise RuntimeError("synthetic iter failure")

        # `broken` comes before `last` — must raise at `broken` without processing `last`.
        doc = {
            "_id": "abc",
            "first": "ok",
            "broken": BadList(),
            "last": "also_ok",
        }

        with self.assertRaises(RuntimeError):
            _process_doc_with_field_logging(doc, "orders", logger)

        log_msg = logger.exception.call_args[0][0]
        assert "'broken'" in log_msg

    def test_log_includes_unavailable_id_when_id_lookup_fails(self):
        logger = self._logger()

        class DictNoId(dict):
            def get(self, key, default=None):
                if key == "_id":
                    raise RuntimeError("cannot access _id")
                return super().get(key, default)

        class BadList(list):
            def __iter__(self):
                raise RuntimeError("synthetic iter failure")

        doc = DictNoId({"broken": BadList()})

        with self.assertRaises(RuntimeError):
            _process_doc_with_field_logging(doc, "things", logger)

        log_msg = logger.exception.call_args[0][0]
        assert "_id=<unavailable>" in log_msg


class TestGetIndexKeys(SimpleTestCase):
    """Every timestamp, integer and double field is offered as an incremental cursor. Indexes only
    decide `is_indexed`, which hinges on whether the field is the *leading* key of one, because
    non-leading positions in compound indexes don't speed up `WHERE field >= last_max` queries.
    """

    @staticmethod
    def _collection_with_indexes(indexes):
        coll = MagicMock()
        coll.list_indexes.return_value = iter(indexes)
        return coll

    def test_returns_none_on_failure(self):
        coll = MagicMock()
        coll.list_indexes.side_effect = RuntimeError("network down")
        assert get_index_keys(coll) is None

    def test_reads_each_collection_indexes_once(self):
        # Schema discovery answers a blocking HTTP request, so a second round trip per collection
        # is what runs a database with many collections past that request's deadline.
        collections = {name: self._collection_with_indexes([{"key": {"_id": 1}}]) for name in ("a", "b", "c")}
        db = MagicMock()
        db.__getitem__.side_effect = lambda name: collections[name]

        result = get_index_keys_by_collection(db, list(collections))

        assert set(result) == set(collections)
        for name, coll in collections.items():
            assert coll.list_indexes.call_count == 1, f"{name} was read more than once"

    def test_reads_nothing_when_no_collections(self):
        db = MagicMock()

        assert get_index_keys_by_collection(db, []) == {}
        db.__getitem__.assert_not_called()

    @parameterized.expand(
        [
            (
                "unindexed_timestamp_is_offered_with_warning",
                [{"key": {"_id": 1}}],
                {"_id": True, "createdAt": False, "updatedAt": False, "count": False},
            ),
            (
                "only_leading_key_counts_as_indexed",
                [{"key": {"_id": 1}}, {"key": {"updatedAt": 1}}, {"key": {"tenant": 1, "createdAt": 1}}],
                {"_id": True, "createdAt": False, "updatedAt": True, "count": False},
            ),
            # The read path cannot range-scan or sort by a hashed, partial or hidden index.
            (
                "unusable_leading_index_is_not_indexed",
                [
                    {"key": {"_id": 1}},
                    {"key": {"createdAt": "hashed"}},
                    {"key": {"updatedAt": 1}, "partialFilterExpression": {"active": True}},
                    {"key": {"count": -1}, "hidden": True},
                ],
                {"_id": True, "createdAt": False, "updatedAt": False, "count": False},
            ),
            # Discovery failed, so the index state is unknown: keep every field and don't warn.
            (
                "index_discovery_failure_keeps_fields",
                RuntimeError("not authorized on db to execute command listIndexes"),
                {"_id": True, "createdAt": True, "updatedAt": True, "count": True},
            ),
        ]
    )
    def test_get_schemas_offers_cursor_fields(self, _name: str, indexes, expected_is_indexed: dict[str, bool]):
        coll = MagicMock()
        if isinstance(indexes, Exception):
            coll.list_indexes.side_effect = indexes
        else:
            coll.list_indexes.return_value = iter(indexes)
        client = MagicMock()
        client.__getitem__.return_value.__getitem__.return_value = coll
        columns = [
            ("_id", "string"),
            ("createdAt", "timestamp"),
            ("updatedAt", "timestamp"),
            ("count", "integer"),
            ("name", "string"),
        ]
        source_module = "products.warehouse_sources.backend.temporal.data_imports.sources.mongodb.source"

        with (
            patch(f"{source_module}.get_mongo_schemas", return_value={"orders": columns}),
            patch(f"{source_module}.mongo_client", return_value=contextlib.nullcontext(client)),
        ):
            schemas = MongoDBSource().get_schemas(
                MongoDBSourceConfig(connection_string="mongodb://localhost:27017/app?tls=true"), team_id=1
            )

        [schema] = schemas
        assert schema.supports_incremental
        assert {f["field"]: f["is_indexed"] for f in schema.incremental_fields} == expected_is_indexed


class TestBuildQuery(SimpleTestCase):
    """`_id` is offered as an ObjectID incremental cursor, but MongoDB `_id` values aren't
    always ObjectIds — a non-ObjectId cursor must not crash query construction."""

    _OID_HEX = "507f1f77bcf86cd799439011"
    _UUID = "fffdb62e-4704-4671-984c-ffcff3a8dd52"

    @parameterized.expand(
        [
            # A valid 24-char hex cursor stays an ObjectId so native ordered comparison is preserved.
            ("objectid_cursor_is_wrapped", _OID_HEX, ObjectId(_OID_HEX)),
            # Regression: a UUID-string `_id` previously raised bson.errors.InvalidId here,
            # permanently breaking every incremental sync for collections that key on UUIDs.
            ("uuid_cursor_compares_as_string", _UUID, _UUID),
        ]
    )
    def test_cursor_coercion(self, _name: str, cursor: str, expected_gt):
        query = _build_query(True, "_id", IncrementalFieldType.ObjectID, cursor)
        assert query == {"_id": {"$gt": expected_gt, "$exists": True}}

    @parameterized.expand(
        [
            # A first sync must also read zero and negative values.
            ("integer_first_sync", IncrementalFieldType.Integer, None, {"$gte": float("-inf"), "$exists": True}),
            ("double_first_sync", IncrementalFieldType.Numeric, None, {"$gte": float("-inf"), "$exists": True}),
            ("integer_later_sync", IncrementalFieldType.Integer, 0, {"$gt": 0, "$exists": True}),
            ("double_later_sync", IncrementalFieldType.Numeric, -2.5, {"$gt": -2.5, "$exists": True}),
        ]
    )
    def test_numeric_lower_bound(self, _name: str, field_type: IncrementalFieldType, last_value, expected):
        assert _build_query(True, "count", field_type, last_value) == {"count": expected}


class TestMongoDBNonRetryableErrors(SimpleTestCase):
    """The non-retryable match is case-sensitive substring matching, so the patterns
    must match the exact casing pymongo produces."""

    def setUp(self):
        from products.warehouse_sources.backend.temporal.data_imports.sources.mongodb.source import MongoDBSource

        self.non_retryable = MongoDBSource().get_non_retryable_errors()

    @parameterized.expand(
        [
            # Real pymongo OperationFailure string for bad credentials (code 18).
            (
                "operation_failure",
                "Authentication failed., full error: {'ok': 0.0, 'errmsg': 'Authentication failed.', "
                "'code': 18, 'codeName': 'AuthenticationFailed'}",
            ),
            # Real pymongo OperationFailure string for bad credentials on MongoDB Atlas (code 8000).
            (
                "atlas_bad_auth",
                "bad auth : authentication failed, full error: {'ok': 0, 'errmsg': 'bad auth : "
                "authentication failed', 'code': 8000, 'codeName': 'AtlasError'}",
            ),
            # Our own error for a view whose pipeline drops _id. Retrying reads the same _id-less
            # documents forever, so it must be classified non-retryable.
            ("document_missing_id", MONGO_DOCUMENT_MISSING_ID_ERROR),
            ("dns_failure", "The DNS query name does not exist: example.mongodb.net."),
            # dnspython's NoAnswer: the SRV name resolves but the zone has no `_mongodb._tcp` SRV
            # record, distinct from the NXDOMAIN case above. A host that never publishes one (e.g.
            # a non-Atlas endpoint used with mongodb+srv://) fails this way on every retry.
            (
                "srv_no_answer",
                "The DNS response does not contain an answer to the question: "
                "_mongodb._tcp.cluster0.example.mongodb.net. IN SRV",
            ),
            ("ssl_failure", "SSL handshake failed: certificate verify failed"),
            # pymongo InvalidURI raised before any network call when credentials in the connection
            # string contain unescaped reserved characters — a malformed string the user must fix.
            (
                "unescaped_credentials",
                "Username and password must be escaped according to RFC 3986, use urllib.parse.quote_plus",
            ),
            # Same unescaped-credential mistake surfacing via the "Port contains non-digit characters"
            # variant, which carries the identical RFC-3986 hint.
            (
                "unescaped_credentials_port_variant",
                "Port contains non-digit characters. Hint: username and password must be escaped "
                "according to RFC 3986, use urllib.parse.quote_plus",
            ),
            (
                "percent_encoded_host",
                "Percent-encoding is only allowed in Unix domain socket paths and IPv6 zone indexes, not in hostnames",
            ),
            # The resolver says the cluster host name does not exist. pymongo reports it as a
            # server-selection timeout, but the OS marker makes it a connection-string mistake that
            # no retry recovers, unlike the bare topology timeout below.
            (
                "dns_name_not_found",
                "cluster0.example.mongodb.net:27017: [Errno -2] Name or service not known, Timeout: "
                "10.0s, Topology Description: <TopologyDescription topology_type: Unknown>",
            ),
            # Atlas SQL / Data Federation endpoint (*.query.mongodb.net) — unusable by the standard
            # driver, so the topology stays Unknown and selection times out. Despite the "connection
            # closed" text, the host suffix marks it as a wrong-endpoint config error, not a blip.
            (
                "atlas_sql_endpoint",
                "atlas-sql-681905984ce3f87167df11fa-wf3cgp.a.query.mongodb.net:27017: connection closed "
                "(configured timeouts: socketTimeoutMS: 20000.0ms, connectTimeoutMS: 20000.0ms), Timeout: "
                "10.0s, Topology Description: <TopologyDescription id: 6a304febea674ebc4c8c051e, "
                "topology_type: Unknown, servers: [<ServerDescription "
                "('atlas-sql-681905984ce3f87167df11fa-wf3cgp.a.query.mongodb.net', 27017) "
                "server_type: Unknown, rtt: None, error=AutoReconnect('...connection closed...')>]>",
            ),
            # The connection string names a replica set the cluster doesn't answer to, so pymongo
            # drops every server and the selection error names the set instead of a host. Only a
            # corrected name recovers this, unlike the "found yet" wording a down cluster emits.
            (
                "replica_set_name_no_members",
                'No replica set members available for replica set name "rs0", Timeout: 10.0s, '
                "Topology Description: <TopologyDescription id: 6a304febea674ebc4c8c051e, "
                "topology_type: ReplicaSetNoPrimary, servers: []>",
            ),
            # The same mismatch on a direct connection: the node stays Unknown carrying pymongo's
            # ConfigurationError, which names both set names.
            (
                "replica_set_name_mismatch",
                "client is configured to connect to a replica set named 'rs0' but this node belongs "
                "to a set named 'rs1', Timeout: 10.0s, Topology Description: <TopologyDescription "
                "id: 6a304febea674ebc4c8c051e, topology_type: Single, servers: [<ServerDescription "
                "('cluster0.example.mongodb.net', 27017) server_type: Unknown, rtt: None, "
                'error=ConfigurationError("client is configured to connect to a replica set named '
                "'rs0' but this node belongs to a set named 'rs1'\")>]>",
            ),
            # MongoDB OperationFailure code 211 (KeyNotFound): the cluster's HMAC keystore has no
            # valid key for the cursor's timestamp. Retrying the same cursor always fails the same
            # way, so it must be classified non-retryable.
            (
                "key_not_found_hmac",
                "No keys found for HMAC that is valid for time: { ts: Timestamp(1000000000, 1) } "
                "with id: 1234567890, full error: {'ok': 0.0, 'errmsg': 'No keys found for HMAC "
                "that is valid for time: { ts: Timestamp(1000000000, 1) } with id: 1234567890', "
                "'code': 211, 'codeName': 'KeyNotFound'}",
            ),
            (
                "server_too_old",
                "Server at cluster.abc.mongodb.net:27017 reports wire version 7, but this version of "
                "PyMongo requires at least 8 (MongoDB 4.2).",
            ),
            # Real pymongo OperationFailure string for an Atlas Data Federation / Online Archive
            # data source whose cluster was renamed or deleted (code 125, CommandFailed).
            (
                "cluster_not_found_in_project",
                'cluster "myCluster0" not found in project 000000000000000000000000, correlationID = '
                "000000000000000000000000, full error: {'ok': 0, 'errmsg': 'cluster \"myCluster0\" not "
                "found in project 000000000000000000000000, correlationID = 000000000000000000000000', "
                "'code': 125, 'codeName': 'CommandFailed'}",
            ),
            # Real pymongo ProtocolError raised by _OpMsg.unpack when a reply carries more than
            # one payload section — the server isn't speaking the wire protocol this driver expects.
            ("protocol_error_multiple_sections", "Unsupported OP_MSG reply: >1 section"),
            # The sibling ProtocolError variants from the same unpack method, for an unrecognized
            # flag and a non-zero payload type.
            ("protocol_error_unsupported_flags", "Unsupported OP_MSG flags: 0x2"),
            ("protocol_error_payload_type", "Unsupported OP_MSG payload type: 0x1"),
            # pymongo's fixed message when the connection string sets authMechanism=GSSAPI but the
            # optional pykerberos/winkerberos package isn't installed. We don't bundle that package,
            # so the mechanism never works and a retry can't change that.
            ("gssapi_auth_unsupported", 'The "kerberos" module must be installed to use GSSAPI authentication.'),
            # pymongo's fixed message when the connection string sets authMechanism=MONGODB-AWS but
            # the optional pymongo-auth-aws package isn't installed. We don't bundle that package,
            # so the mechanism never works and a retry can't change that.
            (
                "mongodb_aws_auth_unsupported",
                "MONGODB-AWS authentication requires pymongo-auth-aws: install with: "
                "python -m pip install 'pymongo[aws]'",
            ),
        ]
    )
    def test_known_errors_are_non_retryable(self, _name, error_msg):
        assert any(pattern in error_msg for pattern in self.non_retryable), (
            f"MongoDB error {error_msg!r} did not match any non-retryable pattern"
        )

    @parameterized.expand(
        [
            ("connection_reset", "connection closed"),
            ("network_timeout", "NetworkTimeout: timed out reading from socket"),
            # A mid-sync AutoReconnect carries the "(configured timeouts: ...)" suffix but no
            # topology description — it's a momentary drop the driver can recover from, so it must
            # not be caught by the "Topology Description:" server-selection matcher.
            (
                "mid_sync_auto_reconnect",
                "cluster0.example.mongodb.net:27017: connection closed (configured timeouts: "
                "socketTimeoutMS: 20000.0ms, connectTimeoutMS: 20000.0ms)",
            ),
            # A cluster that is down for one selection window emits the same server-selection
            # timeout a permanently blocked one does, so none of these may disable the schema.
            ("no_servers", "No servers found yet, Timeout: 5.0s, Topology Description: ..."),
            (
                "no_replica_set_members",
                "No replica set members found yet, Timeout: 10.0s, Topology Description: "
                "<TopologyDescription topology_type: ReplicaSetNoPrimary>",
            ),
            (
                "connection_closed_selection_timeout",
                "cluster0.example.mongodb.net:27017: connection closed (configured timeouts: "
                "socketTimeoutMS: 20000.0ms, connectTimeoutMS: 20000.0ms), Timeout: 10.0s, "
                "Topology Description: <TopologyDescription id: abc, topology_type: Unknown, "
                "servers: [<ServerDescription ('cluster0.example.mongodb.net', 27017) "
                "server_type: Unknown, rtt: None, error=AutoReconnect('cluster0.example.mongodb.net:"
                "27017: connection closed (configured timeouts: socketTimeoutMS: 20000.0ms, "
                "connectTimeoutMS: 20000.0ms)')>]>",
            ),
        ]
    )
    def test_transient_errors_are_retryable(self, _name, error_msg):
        assert not any(pattern in error_msg for pattern in self.non_retryable), (
            f"MongoDB error {error_msg!r} should remain retryable"
        )

    @parameterized.expand(
        [
            ("code_name", "AuthenticationFailed", "password"),
            ("message", "Authentication failed", "password"),
            ("atlas_bad_auth", "bad auth", "password"),
            ("dns_name_not_found", "Name or service not known", "resolved"),
            ("srv_dns_name_not_found", "The DNS query name does not exist", "resolved"),
            (
                "srv_no_answer",
                "The DNS response does not contain an answer to the question",
                "mongodb+srv://",
            ),
            ("atlas_sql_endpoint", "query.mongodb.net", "connection string"),
            ("unescaped_credentials", "must be escaped according to RFC 3986", "connection string"),
            ("document_missing_id", "one of its documents has no _id field", "view"),
            ("key_not_found", "No keys found for HMAC", "key management"),
            ("server_too_old", "version of PyMongo requires at least", "upgrade the cluster"),
            ("replica_set_no_members", "No replica set members available for replica set name", "replica set"),
            ("replica_set_mismatch", "client is configured to connect to a replica set named", "replica set"),
            ("cluster_not_found_in_project", "not found in project", "data federation"),
            ("protocol_error", "Unsupported OP_MSG", "genuine mongodb server"),
            (
                "gssapi_auth_unsupported",
                "must be installed to use GSSAPI authentication",
                "username and password",
            ),
            (
                "mongodb_aws_auth_unsupported",
                "MONGODB-AWS authentication requires pymongo-auth-aws",
                "username and password",
            ),
        ]
    )
    def test_pattern_has_friendly_message(self, _name, pattern, expected_substring):
        message = self.non_retryable[pattern]
        assert message is not None
        assert expected_substring in message.lower()


class TestGetRetryableErrors(SimpleTestCase):
    """DNS SRV resolution for `mongodb+srv://` happens inside the MongoClient constructor, before
    any of our own connectivity handling runs. dnspython already retries across nameservers for
    the whole resolution lifetime before giving up, so once Temporal retries the whole activity
    the failure is self-recovering and must not flood error tracking as an exception."""

    def setUp(self):
        from products.warehouse_sources.backend.temporal.data_imports.sources.mongodb.source import MongoDBSource

        self.retryable = MongoDBSource().get_retryable_errors()

    def test_connection_pool_paused_is_classified_retryable(self):
        # Bare AutoReconnect raised on connection checkout while the pool is recovering from an
        # earlier network blip — no "Topology Description:" suffix, so it must not be mistaken
        # for the persistent server-selection failure classified non-retryable above.
        error_msg = (
            "cluster0.example.mongodb.net:27017: connection pool paused "
            "(configured timeouts: connectTimeoutMS: 20000.0ms)"
        )
        assert any(pattern in error_msg for pattern in self.retryable), (
            f"MongoDB connection pool paused should be classified retryable: {error_msg}"
        )

    def test_network_timeout_is_classified_retryable(self):
        # NetworkTimeout raised when opening a fresh connection (replacing one the pool dropped)
        # takes longer than connectTimeoutMS — a momentary network blip, not a persistently
        # unreachable cluster, so it must not flood error tracking on every occurrence.
        error_msg = "cluster0.example.mongodb.net:27017: timed out (configured timeouts: connectTimeoutMS: 20000.0ms)"
        assert any(pattern in error_msg for pattern in self.retryable), (
            f"MongoDB NetworkTimeout on connect should be classified retryable: {error_msg}"
        )

    def test_signing_keys_unavailable_is_classified_retryable(self):
        # mongo.py rewrites OperationFailure code 211 (KeyNotFound) to this message, so it is the
        # text that reaches classification. Without a match the run reports as a bug nobody can act
        # on, because the cluster clears a key rotation on its own.
        assert any(pattern in MONGO_KEYS_UNAVAILABLE_ERROR for pattern in self.retryable), (
            f"MongoDB signing keys unavailable should be classified retryable: {MONGO_KEYS_UNAVAILABLE_ERROR}"
        )

    def test_server_selection_timeout_is_classified_retryable(self):
        # Regression: a cluster down for one selection window used to disable the schema, leaving
        # the table stale until someone re-enabled the sync by hand.
        error_msg = (
            "No replica set members found yet, Timeout: 10.0s, Topology Description: "
            "<TopologyDescription topology_type: ReplicaSetNoPrimary>"
        )
        assert any(pattern in error_msg for pattern in self.retryable), (
            f"MongoDB server selection timeout should be classified retryable: {error_msg}"
        )

    @parameterized.expand(
        [
            (
                "unreachable_cluster",
                "No servers found yet, Timeout: 5.0s, Topology Description: <TopologyDescription ...>",
                "allowlisted",
            ),
            # A resolver answering EAI_AGAIN fails server selection too, so this error carries the
            # topology marker as well and would otherwise be told to check a correct allowlist.
            (
                "temporary_resolution_failure",
                "cluster0.example.mongodb.net:27017: [Errno -3] Temporary failure in name resolution, "
                "Timeout: 10.0s, Topology Description: <TopologyDescription ...>",
                "dns records",
            ),
        ]
    )
    def test_exhausted_retries_replace_the_topology_dump(self, _name, error_msg, expected_phrase):
        # The schema stays enabled, so the stored error is what the user reads. Left alone it would
        # be the raw dump of every seed host, port, and per-server driver exception. Mirror the
        # finalizer's first-match selection over get_retry_exhausted_errors.
        from products.warehouse_sources.backend.temporal.data_imports.sources.mongodb.source import MongoDBSource

        exhausted = MongoDBSource().get_retry_exhausted_errors()
        message = next(
            (m for pattern, m in exhausted.items() if error_message_matches(error_msg, [pattern])),
            None,
        )
        assert message is not None, f"Exhausted retryable error must surface a message: {error_msg}"
        assert "Topology Description" not in message
        assert expected_phrase in message.lower()

    def test_connection_reset_is_classified_retryable(self):
        # AutoReconnect wrapping a bare ConnectionResetError mid-cursor-read (an RST, not a
        # timeout) — the next connection attempt succeeds once the network recovers, so this must
        # not flood error tracking as an unclassified exception on every retry.
        error_msg = (
            "cluster0.example.mongodb.net:27017: [Errno 104] Connection reset by peer "
            "(configured timeouts: connectTimeoutMS: 20000.0ms)"
        )
        assert any(pattern in error_msg for pattern in self.retryable), (
            f"MongoDB connection reset should be classified retryable: {error_msg}"
        )

    def test_connection_closed_is_classified_retryable(self):
        # AutoReconnect wrapping a clean EOF (network_layer.py's OSError("connection closed"), not
        # a reset or a timeout) mid-cursor-read — an idle-connection reaper, a load balancer, or
        # Atlas maintenance ending the socket. The next connection attempt succeeds once the
        # network recovers, so this must not flood error tracking as an unclassified exception.
        error_msg = (
            "cluster0.example.mongodb.net:27017: connection closed "
            "(configured timeouts: socketTimeoutMS: 600000.0ms, connectTimeoutMS: 10000.0ms)"
        )
        assert any(pattern in error_msg for pattern in self.retryable), (
            f"MongoDB connection closed should be classified retryable: {error_msg}"
        )

    def test_interrupted_at_shutdown_is_classified_retryable(self):
        # NotPrimaryError raised when a read is killed by a routine replica-set failover (the
        # primary shutting down or stepping down); the next retry hits the new primary.
        error_msg = (
            "PlanExecutor error during aggregation :: caused by :: interrupted at shutdown, "
            "full error: {'ok': 0.0, 'code': 11600, 'codeName': 'InterruptedAtShutdown'}"
        )
        assert any(pattern in error_msg for pattern in self.retryable), (
            f"MongoDB shutdown failover should be classified retryable: {error_msg}"
        )

    def test_execution_timeout_is_classified_retryable(self):
        # mongo.py re-raises OperationFailure code 50 (MaxTimeMSExpired) unchanged when a getMore
        # is killed before yielding anything (see TestMongoSourceCursorLifecycle's
        # test_execution_timeout_without_progress_is_not_retried_forever). A fresh Temporal retry
        # isn't bound by the same in-flight execution-time cap, so this must not flood error
        # tracking on every occurrence.
        error_msg = (
            "operation exceeded time limit, correlationID = 18d582877a9d2284f38efbb3 "
            "(configured timeouts: connectTimeoutMS: 20000.0ms), full error: {'ok': 0, 'errmsg': "
            "'operation exceeded time limit, correlationID = 18d582877a9d2284f38efbb3', "
            "'code': 50, 'codeName': 'MaxTimeMSExpired'}"
        )
        assert any(pattern in error_msg for pattern in self.retryable), (
            f"MongoDB execution timeout with no progress should be classified retryable: {error_msg}"
        )

    def test_cosmos_db_request_rate_too_large_is_classified_retryable(self):
        # OperationFailure code 16500 (codeName 'RequestRateTooLarge') is Azure Cosmos DB's API for
        # MongoDB reporting its own throughput throttling (HTTP 429 underneath). The cluster already
        # says to retry later, so this must not flood error tracking as an unclassified bug on every
        # occurrence of a self-recovering rate limit.
        error_msg = (
            "Error=16500, RetryAfterMs=72, Details='Response status code does not indicate success: "
            'TooManyRequests (429); Reason: (Errors : ["Request rate is large."]);, full error: '
            "{'ok': 0.0, 'errmsg': 'Error=16500, RetryAfterMs=72, ...', 'code': 16500, "
            "'codeName': 'RequestRateTooLarge'}"
        )
        assert any(pattern in error_msg for pattern in self.retryable), (
            f"MongoDB Cosmos DB RequestRateTooLarge should be classified retryable: {error_msg}"
        )


class TestGetRowsToSync(SimpleTestCase):
    """rows_to_sync is a best-effort progress estimate; a failed count must degrade to
    0 without failing the sync, and expected pymongo errors must not be reported to
    error tracking (they are transient/operational and classified by the real data read)."""

    @parameterized.expand(
        [
            ("unfiltered_read_uses_the_collection_estimate", {}, 1_000, None, 1_000),
            ("filtered_read_has_no_estimate", {"updated_at": {"$gt": 5}}, 1_000, None, 0),
            (
                "view_has_no_estimate",
                {},
                None,
                OperationFailure("Namespace db.orders_view is a view, not a collection"),
                0,
            ),
        ]
    )
    def test_count_past_the_time_limit_falls_back(self, _name, query, estimate, estimate_error, expected):
        coll = MagicMock()
        coll.count_documents.side_effect = ExecutionTimeout("operation exceeded time limit", code=50)
        coll.estimated_document_count.return_value = estimate
        coll.estimated_document_count.side_effect = estimate_error

        assert _get_rows_to_sync(coll, query, MagicMock()) == expected

    def test_pymongo_error_returns_zero_without_capture(self):
        coll = MagicMock()
        coll.count_documents.side_effect = OperationFailure("count command not supported on this view")
        with patch(
            "products.warehouse_sources.backend.temporal.data_imports.sources.mongodb.mongo.capture_exception"
        ) as capture:
            assert _get_rows_to_sync(coll, {}, MagicMock()) == 0
            capture.assert_not_called()

    def test_unexpected_error_returns_zero_and_captures(self):
        coll = MagicMock()
        coll.count_documents.side_effect = ValueError("unexpected bug")
        with patch(
            "products.warehouse_sources.backend.temporal.data_imports.sources.mongodb.mongo.capture_exception"
        ) as capture:
            assert _get_rows_to_sync(coll, {}, MagicMock()) == 0
            capture.assert_called_once()


class TestProbesFailFastOnUnreachableCluster(SimpleTestCase):
    """The metadata probes are best-effort and swallow their errors. Each one runs its own server
    selection, so swallowing an unreachable cluster spends another full selection window before
    the extraction read fails the attempt anyway."""

    @parameterized.expand(
        [
            ("server_selection_timeout", ServerSelectionTimeoutError("No servers found yet, Topology Description: .")),
            ("host_not_allowed", HostNotAllowedError(f"{DATABASE_HOST_NOT_ALLOWED_ERROR}: internal IP")),
        ]
    )
    def test_rows_to_sync_propagates(self, _name, error):
        coll = MagicMock()
        coll.count_documents.side_effect = error

        with pytest.raises(type(error)):
            _get_rows_to_sync(coll, {}, MagicMock())

    @parameterized.expand(
        [
            ("server_selection_timeout", ServerSelectionTimeoutError("No servers found yet, Topology Description: .")),
            ("host_not_allowed", HostNotAllowedError(f"{DATABASE_HOST_NOT_ALLOWED_ERROR}: internal IP")),
        ]
    )
    def test_collstats_probes_propagate(self, _name, error):
        coll = MagicMock()
        coll.database.command.side_effect = error

        with pytest.raises(type(error)):
            _get_partition_settings(coll, "orders")
        with pytest.raises(type(error)):
            _get_avg_document_size(coll, MagicMock())

    @parameterized.expand(
        [
            ("server_selection_timeout", ServerSelectionTimeoutError("No servers found yet, Topology Description: .")),
            ("host_not_allowed", HostNotAllowedError(f"{DATABASE_HOST_NOT_ALLOWED_ERROR}: internal IP")),
        ]
    )
    def test_upper_bound_probe_propagates(self, _name, error):
        coll = MagicMock()
        coll.index_information.side_effect = error

        with pytest.raises(type(error)):
            _read_upper_bound(coll, {}, "updated_at", MagicMock())


class TestReadUpperBound(SimpleTestCase):
    def test_a_lookup_that_fails_leaves_the_read_uncapped(self):
        coll = MagicMock()
        coll.index_information.return_value = {"updated_at_1": {"key": [("updated_at", 1)]}}
        coll.find_one.side_effect = ExecutionTimeout("operation exceeded time limit")

        assert _read_upper_bound(coll, {}, "updated_at", MagicMock()) is None

    def test_a_first_numeric_read_with_nothing_to_read_caps_at_its_lower_bound(self):
        coll = MagicMock()
        coll.index_information.return_value = {}
        coll.find_one.return_value = None
        query = _build_query(True, "count", IncrementalFieldType.Integer, None)

        assert _read_upper_bound(coll, query, "count", MagicMock()) == float("-inf")


class TestListImportableCollectionNames(SimpleTestCase):
    def test_excludes_reserved_system_collections(self):
        db = MagicMock()
        db.list_collection_names.return_value = ["users", "system.keys", "orders", "system.views"]

        assert _list_importable_collection_names(db) == ["users", "orders"]


class TestAdaptiveChunkSize(SimpleTestCase):
    @parameterized.expand(
        [
            ("unknown_size", None, DEFAULT_CHUNK_SIZE),
            ("zero_size", 0, DEFAULT_CHUNK_SIZE),
            ("negative_size", -10, DEFAULT_CHUNK_SIZE),
            # 5 MiB docs -> 100MiB/5MiB = 20 rows, clamped up to the floor so we don't thrash on tiny chunks
            ("huge_docs_clamped_to_min", 5 * 1024 * 1024, MONGO_MIN_CHUNK_ROWS),
            # 1 KiB docs -> 100k rows, clamped down to the ceiling (the OOM guard for large collections)
            ("tiny_docs_clamped_to_max", 1024, MONGO_MAX_CHUNK_ROWS),
            # 256 KiB docs -> 100MiB/256KiB = 400 rows, between the floor and ceiling
            ("mid_size_computed", 256 * 1024, 400),
        ]
    )
    def test_adaptive_chunk_size(self, _name, avg_obj_size, expected):
        assert _adaptive_chunk_size(avg_obj_size) == expected


class _FakeCursor:
    def __init__(self, docs: list[dict[str, Any]], error: Exception | None = None, error_after: int = 0) -> None:
        self._iter = iter(docs)
        self._error = error
        self._error_after = error_after
        self._yielded = 0
        self.closed = False
        self.sorted_by: list[Any] | None = None

    def __iter__(self) -> "_FakeCursor":
        return self

    def __next__(self) -> dict[str, Any]:
        if self._error is not None and self._yielded >= self._error_after:
            raise self._error
        doc = next(self._iter)
        self._yielded += 1
        return doc

    def sort(self, key: str, direction: int) -> "_FakeCursor":
        self.sorted_by = [key, direction]
        return self

    def close(self) -> None:
        self.closed = True


def _resume_after(query: dict[str, Any]) -> Any:
    for clause in query.get("$and", [query]):
        predicate = clause.get("_id")
        if isinstance(predicate, dict) and "$gt" in predicate:
            return predicate["$gt"]
    return None


class _FakeCollection:
    def __init__(
        self,
        docs: list[dict[str, Any]],
        error: Exception | None = None,
        error_after: int = 0,
        fallback_docs: list[dict[str, Any]] | None = None,
        fallback_error: Exception | None = None,
        fallback_error_after: int = 0,
    ) -> None:
        self._docs = docs
        self._error = error
        self._error_after = error_after
        # Docs returned by a second find() call made without no_cursor_timeout, simulating the
        # fallback path taken when the tier rejects that option.
        self._fallback_docs = fallback_docs
        # Raised by the first fallback cursor only, so a resumed read can be asserted on.
        self._fallback_error = fallback_error
        self._fallback_error_after = fallback_error_after
        self._fallback_error_raised = False
        self.find_kwargs: dict[str, Any] | None = None
        self.find_calls: list[dict[str, Any]] = []
        self.find_queries: list[dict[str, Any]] = []
        self.cursors: list[_FakeCursor] = []
        self.last_cursor: _FakeCursor | None = None
        self.database = MagicMock()
        self.database.command.return_value = {"avgObjSize": None}
        self.indexes: dict[str, Any] = {"_id_": {"key": [("_id", 1)]}}
        self.newest: dict[str, Any] | None = None
        self.find_one_calls: list[dict[str, Any]] = []
        self.find_one_sorts: list[Any] = []
        self.find_one_time_limits: list[int | None] = []

    def index_information(self) -> dict[str, Any]:
        return self.indexes

    def find_one(self, query: dict[str, Any], *args: Any, **kwargs: Any) -> dict[str, Any] | None:
        self.find_one_calls.append(query)
        self.find_one_sorts.append(kwargs.get("sort"))
        self.find_one_time_limits.append(kwargs.get("max_time_ms"))
        return self.newest

    def find(self, query: dict[str, Any], **kwargs: Any) -> _FakeCursor:
        self.find_kwargs = kwargs
        self.find_calls.append(kwargs)
        self.find_queries.append(query)
        if kwargs.get("no_cursor_timeout"):
            cursor = _FakeCursor(self._docs, self._error, self._error_after)
        else:
            docs = self._fallback_docs if self._fallback_docs is not None else self._docs
            resume_after = _resume_after(query)
            if resume_after is not None:
                docs = [doc for doc in docs if doc["_id"] > resume_after]
            if self._fallback_error is not None and not self._fallback_error_raised:
                self._fallback_error_raised = True
                cursor = _FakeCursor(docs, self._fallback_error, self._fallback_error_after)
            else:
                cursor = _FakeCursor(docs)
        self.cursors.append(cursor)
        self.last_cursor = cursor
        return cursor

    def count_documents(self, query: dict[str, Any], maxTimeMS: int | None = None) -> int:
        return len(self._docs)


def _read_rows(
    collection: _FakeCollection,
    *,
    resumable_source_manager: Any = None,
    should_use_incremental_field: bool = False,
    db_incremental_field_last_value: Any = None,
    on_row: Callable[[dict[str, Any]], None] | None = None,
) -> tuple[Any, list[dict[str, Any]]]:
    @contextlib.contextmanager
    def fake_mongo_client(connection_string: str, team_id: int, tls_ca_file: str | None = None) -> Any:
        client = MagicMock()
        client.__getitem__.return_value.__getitem__.return_value = collection
        yield client

    with patch(
        "products.warehouse_sources.backend.temporal.data_imports.sources.mongodb.mongo.mongo_client",
        fake_mongo_client,
    ):
        response = mongo_source(
            # nosemgrep: trailofbits.generic.mongodb-insecure-transport.mongodb-insecure-transport
            connection_string="mongodb://host/testdb",
            collection_name="things",
            logger=MagicMock(),
            team_id=1,
            should_use_incremental_field=should_use_incremental_field,
            db_incremental_field_last_value=db_incremental_field_last_value,
            incremental_field="_id" if should_use_incremental_field else None,
            incremental_field_type=IncrementalFieldType.ObjectID if should_use_incremental_field else None,
            resumable_source_manager=resumable_source_manager,
        )
        rows = []
        for row in cast(Iterable[dict[str, Any]], response.items()):
            if on_row is not None:
                on_row(row)
            rows.append(row)
        return response, rows


class TestMongoSourceCursorLifecycle(SimpleTestCase):
    """CursorNotFound (MongoDB error tracking issue) fires when the server expires an idle
    cursor between chunk writes; no_cursor_timeout prevents that expiry, and closing the
    cursor explicitly stops it leaking server-side once no_cursor_timeout is set."""

    def _run_get_rows(self, collection: _FakeCollection) -> list[dict[str, Any]]:
        return _read_rows(collection)[1]

    def test_cursor_closed_when_iteration_fails_with_no_progress(self):
        # A no_cursor_timeout cursor that dies before yielding any document has no safe resume
        # point — re-raise so Temporal retries the whole activity.
        collection = _FakeCollection([], error=CursorNotFound("cursor id 123 not found"))

        with self.assertRaises(CursorNotFound):
            self._run_get_rows(collection)

        assert collection.last_cursor is not None
        assert collection.last_cursor.closed is True

    def test_execution_timeout_mid_stream_resumes_from_last_id(self):
        # Regression: Atlas free/shared/flex tier clusters enforce a hard operation execution-time
        # limit independent of no_cursor_timeout, so a getMore against a large collection can be
        # killed with OperationFailure code 50 (MaxTimeMSExpired) partway through. The cursor is
        # _id-ordered, so last_id is a safe resume point — resume instead of failing the whole sync.
        collection = _FakeCollection(
            [{"_id": "1"}, {"_id": "2"}, {"_id": "3"}],
            error=OperationFailure("operation exceeded time limit, correlationID = 18d582877a9d2284f38efbb3", 50),
            error_after=2,
            fallback_docs=[{"_id": "1"}, {"_id": "2"}, {"_id": "3"}],
        )

        rows = self._run_get_rows(collection)

        assert [row["_id"] for row in rows] == ["1", "2", "3"]
        assert len(collection.find_calls) == 2
        # Resume query picks up after the last document that was yielded.
        assert collection.find_queries[1] == {"_id": {"$gt": "2"}}

    def test_execution_timeout_without_progress_is_not_retried_forever(self):
        # Resuming re-runs the same query, so a getMore that times out before yielding anything
        # would hit the identical limit again — it must re-raise instead of looping forever.
        collection = _FakeCollection([], error=OperationFailure("operation exceeded time limit", 50))

        with self.assertRaises(OperationFailure):
            self._run_get_rows(collection)

        assert len(collection.find_calls) == 1

    @parameterized.expand(
        [
            (
                "atlas_tier_disallows_no_timeout",
                "noTimeout cursors are disallowed in this atlas tier, full error: {'ok': 0, 'errmsg': "
                "'noTimeout cursors are disallowed in this atlas tier', 'code': 8000, 'codeName': 'AtlasError'}",
            ),
            (
                "view_rejects_no_timeout_via_aggregation",
                "Option noCursorTimeout not supported in aggregation, full error: {'ok': 0, 'errmsg': "
                "'Option noCursorTimeout not supported in aggregation', 'code': 9, 'codeName': 'FailedToParse'}",
            ),
            (
                "backend_does_not_support_the_field",
                "Field 'noCursorTimeout' is currently not supported, full error: {'ok': 0.0, 'code': 303, "
                "'errmsg': \"Field 'noCursorTimeout' is currently not supported\", 'codeName': 'CommandNotSupported'}",
            ),
        ]
    )
    def test_falls_back_to_normal_cursor_when_no_timeout_is_rejected(self, _name: str, error_message: str):
        # Regression: some Atlas tiers (free/shared/flex) reject no_cursor_timeout=True outright
        # with OperationFailure code 8000, MongoDB rewrites find() against a view into an
        # aggregate() where noCursorTimeout isn't a valid option, and DocumentDB / Cosmos DB reject
        # the field itself with code 303 — all fail permanently without this fallback. All fire on
        # the very first read, so the fallback cursor must run instead and yield the real rows.
        notimeout_error = OperationFailure(error_message)
        collection = _FakeCollection([], error=notimeout_error, fallback_docs=[{"_id": "1"}, {"_id": "2"}])

        rows = self._run_get_rows(collection)

        assert len(rows) == 2
        assert len(collection.find_calls) == 2
        assert collection.find_calls[0]["no_cursor_timeout"] is True
        assert "no_cursor_timeout" not in collection.find_calls[1]
        assert collection.cursors[0].closed is True
        assert collection.cursors[1].closed is True

    def test_key_rotation_failure_reports_a_message_without_the_server_response(self):
        # A cluster mid key rotation fails a getMore with code 211 part way through the read, and
        # pymongo's str() appends the whole server response, which must not reach the customer's
        # sync error. The rewrite must also come before the no_cursor_timeout fallback check, which
        # re-raises everything once a document was read.
        raw_error = OperationFailure(
            "No keys found for HMAC that is valid for time: { ts: Timestamp(1756713600, 4) } with id: "
            "7300000000000000001, full error: {'ok': 0.0, 'errmsg': 'No keys found for HMAC', 'code': 211, "
            "'codeName': 'KeyNotFound'}",
            211,
        )
        collection = _FakeCollection([{"_id": "1"}, {"_id": "2"}], error=raw_error, error_after=1)

        with self.assertRaises(OperationFailure) as ctx:
            self._run_get_rows(collection)

        assert str(ctx.exception) == MONGO_KEYS_UNAVAILABLE_ERROR
        assert ctx.exception.__cause__ is raw_error

    def test_other_operation_failures_are_not_retried(self):
        # The fallback must be scoped to the specific tier-limitation error, not OperationFailure
        # in general, or it would silently mask unrelated server errors.
        other_error = OperationFailure("not authorized on db to execute command find")
        collection = _FakeCollection([], error=other_error)

        with self.assertRaises(OperationFailure):
            self._run_get_rows(collection)

        assert len(collection.find_calls) == 1

    def test_document_without_id_raises_actionable_error(self):
        # A view whose pipeline drops _id yields documents with no _id, which the importer can't key
        # on. Regression: get_rows used to crash on doc["_id"] with a bare KeyError('_id'). It must
        # raise the actionable, non-retryable message instead.
        collection = _FakeCollection([{"name": "no id here"}])

        with self.assertRaises(ValueError) as ctx:
            self._run_get_rows(collection)

        assert str(ctx.exception) == MONGO_DOCUMENT_MISSING_ID_ERROR

    def test_fallback_cursor_that_expires_without_progress_is_not_retried_forever(self):
        # Resuming re-runs the same query, so a cursor that dies before yielding anything would
        # loop forever without this guard.
        collection = _FakeCollection(
            [],
            error=OperationFailure("Field 'noCursorTimeout' is currently not supported"),
            fallback_docs=[{"_id": "1"}],
            fallback_error=CursorNotFound("cursor id 123 not found"),
        )

        with self.assertRaises(CursorNotFound):
            self._run_get_rows(collection)

        assert len(collection.find_calls) == 2


class _FakeResumeManager:
    def __init__(self, saved: MongoResumeConfig | None = None) -> None:
        self._saved = saved
        self.staged: list[MongoResumeConfig] = []
        self.load_calls = 0
        self.clear_calls = 0

    def can_resume(self) -> bool:
        return self._saved is not None

    def load_state(self) -> MongoResumeConfig | None:
        self.load_calls += 1
        return self._saved

    def save_state(self, data: MongoResumeConfig) -> None:
        self.staged.append(data)

    def clear_state(self) -> None:
        self.clear_calls += 1


_STANDARD_UUID_CODEC: CodecOptions[dict[str, Any]] = CodecOptions(uuid_representation=UuidRepresentation.STANDARD)


def _saved_state(value: Any) -> MongoResumeConfig:
    encoded = encode_resume_id(value)
    assert encoded is not None
    return MongoResumeConfig(last_id=encoded)


def _bson_bytes(value: Any) -> bytes:
    # Equal BSON bytes means the same type, subtype and field order, which is what `$gt` compares.
    return bson.encode({"_id": value}, codec_options=_STANDARD_UUID_CODEC)


class TestMongoSourceResume(SimpleTestCase):
    @parameterized.expand(
        [
            ("object_id", ObjectId("65f1c2a4e4b0a1b2c3d4e5f6")),
            ("string", "user-42"),
            ("int32", 42),
            ("int64", Int64(2**40)),
            ("double", 1.5),
            ("decimal128", Decimal128("12.50")),
            ("uuid_subtype_4", uuid.UUID("2d3f6db5-ab46-4d58-a383-449ba9b24cf7")),
            ("uuid_subtype_3", Binary(b"0123456789abcdef", 3)),
            ("generic_binary", Binary(b"\x00\x01\x02", 0)),
            ("datetime", datetime.datetime(2024, 5, 1, 12, 30, 15, 123000)),
            ("out_of_range_datetime", DatetimeMS(-(10**15))),
            ("timestamp", Timestamp(1700000000, 3)),
            ("bool", True),
            ("compound", {"tenant": "t1", "seq": 7, "ref": ObjectId("65f1c2a4e4b0a1b2c3d4e5f6")}),
        ]
    )
    def test_resume_id_round_trips_through_the_saved_json(self, _name: str, value: Any) -> None:
        manager = ResumableSourceManager[MongoResumeConfig](MagicMock(), MongoResumeConfig)

        restored = manager._load_json(manager._dump_json(_saved_state(value)))

        assert _bson_bytes(decode_resume_id(restored.last_id)) == _bson_bytes(value)

    @parameterized.expand(
        [
            ("null", None),
            ("min_key", MinKey()),
            ("max_key", MaxKey()),
            ("nan", float("nan")),
            ("decimal_nan", Decimal128("NaN")),
            ("javascript", Code("return 1")),
            ("javascript_with_scope", Code("return x", {"x": 1})),
        ]
    )
    def test_ids_that_cannot_be_seeked_past_have_no_checkpoint(self, _name: str, value: Any) -> None:
        assert encode_resume_id(value) is None

    @parameterized.expand(
        [
            ("object_id", ObjectId("65f1c2a4e4b0a1b2c3d4e5f6"), ["bool", "date", "maxKey"], ["objectId", "string"]),
            ("string", "abc", ["object", "binData", "objectId"], ["string", "int"]),
            ("int", 5, ["string", "objectId"], ["int", "double"]),
        ]
    )
    def test_seek_also_matches_types_that_sort_after_the_checkpoint(
        self, _name: str, value: Any, included: list[str], excluded: list[str]
    ) -> None:
        same_type, later_types = _id_seek_filter(value)["$or"]

        assert same_type == {"_id": {"$gt": value}}
        assert set(included) <= set(later_types["_id"]["$type"])
        assert not set(excluded) & set(later_types["_id"]["$type"])

    @parameterized.expand(
        [
            ("object_id", ObjectId("65f1c2a4e4b0a1b2c3d4e5f6")),
            ("string", "user-42"),
            ("int", 42),
            ("uuid", uuid.UUID("2d3f6db5-ab46-4d58-a383-449ba9b24cf7")),
        ]
    )
    def test_resumed_run_seeks_past_the_saved_id_with_its_bson_type(self, _name: str, saved_id: Any) -> None:
        collection = _FakeCollection([{"_id": "next"}])
        manager = _FakeResumeManager(_saved_state(saved_id))

        _read_rows(collection, resumable_source_manager=manager)

        assert _bson_bytes(collection.find_queries[0]["$or"][0]["_id"]["$gt"]) == _bson_bytes(saved_id)
        assert collection.find_calls[0]["no_cursor_timeout"] is True
        assert collection.cursors[0].sorted_by == ["_id", 1]

    def test_resumed_run_keeps_the_seek_when_a_killed_cursor_reopens(self) -> None:
        saved_id = ObjectId("65f1c2a4e4b0a1b2c3d4e5f0")
        docs = [{"_id": ObjectId(f"65f1c2a4e4b0a1b2c3d4e5f{i}")} for i in range(1, 4)]
        collection = _FakeCollection(
            docs, error=CursorNotFound("cursor id 123 not found"), error_after=2, fallback_docs=docs
        )
        manager = _FakeResumeManager(_saved_state(saved_id))

        _, rows = _read_rows(collection, resumable_source_manager=manager)

        assert [row["_id"] for row in rows] == [str(doc["_id"]) for doc in docs]
        assert collection.find_queries[1] == {"$and": [_id_seek_filter(saved_id), {"_id": {"$gt": docs[1]["_id"]}}]}

    def test_incremental_run_with_a_watermark_does_not_resume(self) -> None:
        collection = _FakeCollection([{"_id": ObjectId("65f1c2a4e4b0a1b2c3d4e5f6")}])
        manager = _FakeResumeManager(_saved_state(ObjectId("65f1c2a4e4b0a1b2c3d4e5f0")))

        response, rows = _read_rows(
            collection,
            resumable_source_manager=manager,
            should_use_incremental_field=True,
            db_incremental_field_last_value=ObjectId("65f1c2a4e4b0a1b2c3d4e5e0"),
        )

        assert len(rows) == 1
        assert response.supports_resume is False
        assert response.sort_mode is None
        assert "$or" not in collection.find_queries[0]
        assert (manager.load_calls, manager.staged, manager.clear_calls) == (0, [], 0)

    @parameterized.expand([("capped", ObjectId("65f1c2a4e4b0a1b2c3d4e5f9")), ("uncapped", None)])
    def test_first_incremental_sync_resumes_inside_the_filter_of_its_first_attempt(
        self, _name: str, saved_bound: ObjectId | None
    ) -> None:
        saved_id = ObjectId("65f1c2a4e4b0a1b2c3d4e5f0")
        next_id = ObjectId("65f1c2a4e4b0a1b2c3d4e5f6")
        collection = _FakeCollection([{"_id": next_id}])
        collection.newest = {"_id": ObjectId("65f1c2a4e4b0a1b2c3d4e5ff")}
        bound = None if saved_bound is None else encode_resume_id(saved_bound)
        manager = _FakeResumeManager(MongoResumeConfig(last_id=_saved_state(saved_id).last_id, upper_bound=bound))

        response, rows = _read_rows(collection, resumable_source_manager=manager, should_use_incremental_field=True)

        assert [row["_id"] for row in rows] == [str(next_id)]
        assert response.supports_resume is True
        incremental_filter, seek = collection.find_queries[0]["$and"]
        assert incremental_filter == _build_query(True, "_id", IncrementalFieldType.ObjectID, None, saved_bound)
        assert seek == _id_seek_filter(saved_id)
        assert collection.find_one_calls == []
        assert [(decode_resume_id(s.last_id), s.upper_bound) for s in manager.staged] == [(next_id, bound)]

    @parameterized.expand(
        [
            ("ascending_index", {"_id_": {"key": [("_id", 1)]}}, True),
            ("descending_index", {"_id_-1": {"key": [("_id", -1)]}}, True),
            ("hashed_index", {"_id_hashed": {"key": [("_id", "hashed")]}}, False),
            (
                "partial_index",
                {"_id_1": {"key": [("_id", 1)], "partialFilterExpression": {"active": True}}},
                False,
            ),
            ("hidden_index", {"_id_1": {"key": [("_id", 1)], "hidden": True}}, False),
            ("compound_index_on_another_field_first", {"other_1__id_1": {"key": [("other", 1), ("_id", 1)]}}, False),
            ("not_indexed", {}, False),
        ]
    )
    def test_first_incremental_sync_caps_its_read_at_the_newest_value_when_it_starts(
        self, _name: str, indexes: dict[str, Any], usable_index: bool
    ) -> None:
        newest = ObjectId("65f1c2a4e4b0a1b2c3d4e5f9")
        doc_id = ObjectId("65f1c2a4e4b0a1b2c3d4e5f6")
        collection = _FakeCollection([{"_id": doc_id}])
        collection.newest = {"_id": newest}
        collection.indexes = indexes
        manager = _FakeResumeManager()

        _read_rows(collection, resumable_source_manager=manager, should_use_incremental_field=True)

        # Without the cap, a document updated after the read passed it gets a value below the stored
        # watermark, and no later run reads it. So every read is capped, and only the lookup's time
        # limit depends on the index.
        assert collection.find_queries[0] == _build_query(True, "_id", IncrementalFieldType.ObjectID, None, newest)
        assert [s.upper_bound for s in manager.staged] == [encode_resume_id(newest)]
        assert collection.find_one_calls == [_build_query(True, "_id", IncrementalFieldType.ObjectID, None)]
        assert collection.find_one_sorts == [[("_id", DESCENDING)]]
        assert collection.find_one_time_limits == [COLLECTION_STATS_TIMEOUT_MS if usable_index else None]

    def test_incremental_read_with_nothing_to_read_at_its_start_reads_nothing(self) -> None:
        collection = _FakeCollection([{"_id": ObjectId("65f1c2a4e4b0a1b2c3d4e5f6")}])
        collection.newest = None

        _read_rows(collection, resumable_source_manager=_FakeResumeManager(), should_use_incremental_field=True)

        lower_bound = _build_query(True, "_id", IncrementalFieldType.ObjectID, None)["_id"]["$gt"]
        expected = _build_query(True, "_id", IncrementalFieldType.ObjectID, None, lower_bound)
        assert collection.find_queries[0] == expected

    def test_id_without_a_checkpoint_clears_the_state_once_per_run_of_such_ids(self) -> None:
        collection = _FakeCollection([{"_id": None}, {"_id": float("nan")}, {"_id": 1}, {"_id": MaxKey()}])
        manager = _FakeResumeManager()
        clears_at_yield: list[int] = []

        _read_rows(
            collection, resumable_source_manager=manager, on_row=lambda _: clears_at_yield.append(manager.clear_calls)
        )

        assert clears_at_yield == [1, 1, 1, 2]
        assert [decode_resume_id(state.last_id) for state in manager.staged] == [1]
        assert manager.clear_calls == 2

    def test_unreadable_saved_state_is_cleared_before_the_attempt_fails(self) -> None:
        manager = _FakeResumeManager(MongoResumeConfig(last_id="{not json"))

        with self.assertRaises(ValueError):
            _read_rows(_FakeCollection([{"_id": "1"}]), resumable_source_manager=manager)

        assert manager.clear_calls == 1

    @parameterized.expand([("full_refresh", False, True), ("incremental_or_append", True, False)])
    def test_resume_covers_only_full_refresh(self, _name: str, incremental_or_append: bool, expected: bool) -> None:
        assert MongoDBSource().resume_covers_run(incremental_or_append=incremental_or_append) is expected

    @parameterized.expand(
        [("first_reset_attempt", True, 1, 1), ("retried_reset", True, 2, 0), ("no_reset", False, 1, 0)]
    )
    def test_source_for_pipeline_passes_the_manager_and_only_clears_a_reset_on_its_first_attempt(
        self, _name: str, reset_pipeline: bool, activity_attempt: int, expected_clears: int
    ) -> None:
        manager = MagicMock()
        inputs = MagicMock(reset_pipeline=reset_pipeline, activity_attempt=activity_attempt)

        with patch(
            "products.warehouse_sources.backend.temporal.data_imports.sources.mongodb.source.mongo_source"
        ) as source_mock:
            MongoDBSource().source_for_pipeline(MagicMock(), manager, inputs)

        assert manager.clear_state.call_count == expected_clears
        assert source_mock.call_args.kwargs["resumable_source_manager"] is manager


class TestGetServerMetadata(SimpleTestCase):
    @staticmethod
    def _server(host: str, max_wire_version: int | None) -> ServerDescription:
        # A ServerDescription built without a hello response is the state pymongo holds for a node
        # it has not handshaked with, which is what the probe has to leave out.
        if max_wire_version is None:
            return ServerDescription((host, 27017))
        return ServerDescription(
            (host, 27017),
            Hello({"ok": 1, "isWritablePrimary": True, "minWireVersion": 0, "maxWireVersion": max_wire_version}),
        )

    @contextlib.contextmanager
    def _patched_client(self, server_version: str, servers: list[ServerDescription]) -> Iterator[None]:
        client = MagicMock()
        client.server_info.return_value = {"version": server_version}
        client.topology_description.server_descriptions.return_value = {server.address: server for server in servers}
        with patch(
            "products.warehouse_sources.backend.temporal.data_imports.sources.mongodb.mongo.mongo_client"
        ) as client_factory:
            client_factory.return_value.__enter__.return_value = client
            yield

    @parameterized.expand(
        [
            ("single_node", "7.0.14", [("a.example.com", 21)], 21, 1, 1),
            # The driver refuses the whole topology over one node below its floor, so reporting
            # anything but the weakest node would mark this source safe to upgrade when it is not.
            ("replica_set_reports_weakest_node", "4.0.28", [("a.example.com", 21), ("b.example.com", 7)], 7, 2, 2),
            # Server selection returns on the first usable node, so the wire version here comes
            # from a partial view. The counts have to disagree, or the reading passes as complete
            # and an older secondary the probe never saw goes uncounted.
            ("unhandshaked_node_is_ignored", "6.0.1", [("a.example.com", 13), ("b.example.com", None)], 13, 1, 2),
            ("no_handshaked_node_reports_no_wire_version", "", [("a.example.com", None)], None, 0, 1),
        ]
    )
    def test_wire_version_comes_from_the_weakest_handshaked_node(
        self,
        _name: str,
        server_version: str,
        nodes: list[tuple[str, int | None]],
        expected_wire_version: int | None,
        expected_handshaked_nodes: int,
        expected_topology_nodes: int,
    ) -> None:
        servers = [self._server(host, max_wire_version) for host, max_wire_version in nodes]

        with self._patched_client(server_version, servers):
            metadata = get_server_metadata("mongodb://user:pass@a.example.com/db?tls=true", team_id=1)

        assert metadata["engine"] == "mongodb"
        assert metadata["server_version"] == server_version
        assert metadata["handshaked_nodes"] == expected_handshaked_nodes
        assert metadata["topology_nodes"] == expected_topology_nodes
        if expected_wire_version is None:
            assert "wire_version" not in metadata
        else:
            assert metadata["wire_version"] == expected_wire_version


_MONGO_MODULE = "products.warehouse_sources.backend.temporal.data_imports.sources.mongodb.mongo"
# The addresses `MongoClient` gets carry no options, because TLS goes in as a keyword argument.
# nosemgrep: trailofbits.generic.mongodb-insecure-transport.mongodb-insecure-transport
_ADDRESS = "mongodb://user:pw@db.example.com/db"
# nosemgrep: trailofbits.generic.mongodb-insecure-transport.mongodb-insecure-transport
_DOCUMENTDB_ADDRESS = "mongodb://user:pw@docdb.example.com:27017/"


class TestClientOptions(SimpleTestCase):
    @staticmethod
    def _client_call(connection_string: str, tls_ca_file: str | None = None) -> Any:
        # The check before the client opens resolves a `mongodb+srv` name. Two hosts keep it off the
        # network and skip the single-seed check.
        resolver = MagicMock()
        resolver.return_value.get_hosts.return_value = [("127.0.0.1", 1), ("127.0.0.1", 2)]
        resolver.return_value.get_options.return_value = ""
        with (
            patch("pymongo.synchronous.uri_parser._SrvResolver", resolver),
            patch(f"{_MONGO_MODULE}.MongoClient") as client_class,
        ):
            with mongo_client(connection_string, team_id=1, tls_ca_file=tls_ca_file):
                pass
        return client_class.call_args

    @parameterized.expand(
        [
            (
                "no_options",
                "mongodb+srv://user:pw@cluster.example.com/db",
                CONNECT_TIMEOUT_MS,
                SOCKET_TIMEOUT_MS,
            ),
            (
                "other_options_only",
                "mongodb://user:pw@db.example.com:27017/db?retryWrites=true&w=majority&tls=true",
                CONNECT_TIMEOUT_MS,
                SOCKET_TIMEOUT_MS,
            ),
            (
                "socket_timeout_in_the_connection_string",
                "mongodb://user:pw@db.example.com/db?socketTimeoutMS=900000&tls=true",
                CONNECT_TIMEOUT_MS,
                "900000",
            ),
            (
                "option_names_are_not_case_sensitive",
                "mongodb://user:pw@db.example.com/db?connecttimeoutms=5000&SOCKETTIMEOUTMS=5000&tls=true",
                "5000",
                "5000",
            ),
            (
                "an_option_name_in_another_options_value_is_not_an_option",
                "mongodb://user:pw@db.example.com/db?appName=import-socketTimeoutMS=1&tls=true",
                CONNECT_TIMEOUT_MS,
                SOCKET_TIMEOUT_MS,
            ),
            (
                "an_option_name_in_the_credentials_is_not_an_option",
                "mongodb://sockettimeoutms=1:pw@db.example.com/db?tls=true",
                CONNECT_TIMEOUT_MS,
                SOCKET_TIMEOUT_MS,
            ),
        ]
    )
    def test_default_timeouts_give_way_to_the_connection_string(
        self, _name, connection_string, expected_connect_timeout, expected_socket_timeout
    ):
        kwargs = self._client_call(connection_string).kwargs

        assert (kwargs["connectTimeoutMS"], kwargs["socketTimeoutMS"]) == (
            expected_connect_timeout,
            expected_socket_timeout,
        )

    def test_client_limits_server_selection_connect_and_each_socket_wait(self):
        kwargs = self._client_call("mongodb://user:pw@db.example.com/db?tls=true").kwargs

        assert kwargs["serverSelectionTimeoutMS"] == SERVER_SELECTION_TIMEOUT_MS
        assert kwargs["connectTimeoutMS"] == CONNECT_TIMEOUT_MS
        assert kwargs["socketTimeoutMS"] == SOCKET_TIMEOUT_MS

    def test_client_tolerates_non_utf8_bytes_in_mongodb_strings(self):
        # A string field that isn't valid UTF-8 (a buggy driver, a bad migration) must not fail
        # the whole getMore batch with InvalidBSON. "replace" substitutes U+FFFD for the bad
        # bytes instead of raising, so the sync continues.
        kwargs = self._client_call("mongodb://user:pw@db.example.com/db?tls=true").kwargs

        assert kwargs["unicode_decode_error_handler"] == "replace"

    @parameterized.expand(
        [
            ("public_ca_without_file_options", "mongodb://user:pw@db.example.com/db?tls=true", None, certifi.where()),
            (
                "aws_string_with_its_bundle_name",
                "mongodb://user:pw@docdb.example.com:27017/?tls=true&tlsCAFile=global-bundle.pem&retryWrites=false",
                "/srv/bundle.pem",
                "/srv/bundle.pem",
            ),
            (
                "option_names_are_not_case_sensitive",
                "mongodb://user:pw@db.example.com/db?TLSCAFILE=ca.pem&tls=true",
                None,
                certifi.where(),
            ),
        ]
    )
    def test_client_trusts_the_source_ca_and_never_reads_the_ca_file_the_string_names(
        self, _name, connection_string, tls_ca_file, expected_ca
    ):
        kwargs = self._client_call(connection_string, tls_ca_file=tls_ca_file).kwargs

        assert kwargs["tlsCAFile"] == expected_ca

    @parameterized.expand(
        [
            (
                "atlas_srv",
                "mongodb+srv://user:pw@cluster0.example.com/app?retryWrites=true&w=majority&appName=Cluster0",
                "mongodb+srv://user:pw@cluster0.example.com/app",
                {"appName": "Cluster0"},
            ),
            (
                "documentdb_console",
                "mongodb://user:pw@docdb.example.com:27017/?tls=true&tlsCAFile=global-bundle.pem"
                "&replicaSet=rs0&readPreference=secondaryPreferred&retryWrites=false",
                _DOCUMENTDB_ADDRESS,
                {"replicaSet": "rs0", "readPreference": "secondaryPreferred"},
            ),
            (
                "default_mechanism",
                "mongodb://user:pw@db.example.com/db?tls=true&authMechanism=DEFAULT",
                _ADDRESS,
                {"authMechanism": "DEFAULT"},
            ),
            (
                "scram_sha_1",
                # The rule does not read `;` as an option separator, so it misses the tls=true here.
                # nosemgrep: trailofbits.generic.mongodb-insecure-transport.mongodb-insecure-transport
                "mongodb://user:pw@db.example.com/db?authMechanism=SCRAM-SHA-1;tls=true",
                _ADDRESS,
                {"authMechanism": "SCRAM-SHA-1"},
            ),
            (
                "scram_sha_256_in_lower_case",
                "mongodb://user:pw@db.example.com/db?tls=true&authmechanism=SCRAM-SHA-256&authSource=admin",
                _ADDRESS,
                {"authMechanism": "SCRAM-SHA-256", "authSource": "admin"},
            ),
            (
                "srv_without_direct_connection",
                "mongodb+srv://user:pw@cluster0.example.com/app?directConnection=false",
                "mongodb+srv://user:pw@cluster0.example.com/app",
                {"directConnection": "false"},
            ),
            (
                "percent_encoded_value",
                "mongodb://user:pw@db.example.com/db?appName=nightly%20import&tls=true",
                _ADDRESS,
                {"appName": "nightly import"},
            ),
            (
                "each_read_preference_tag_set",
                "mongodb://user:pw@db.example.com/db?tls=true&readPreference=secondary"
                "&readPreferenceTags=dc:ny,rack:1&readPreferenceTags=",
                _ADDRESS,
                {"readPreference": "secondary", "readPreferenceTags": ["dc:ny,rack:1", ""]},
            ),
        ]
    )
    def test_client_gets_the_string_without_options_and_the_allowed_options_as_keywords(
        self, _name, connection_string, expected_address, expected_options
    ):
        call = self._client_call(connection_string)

        assert call.args == (expected_address,)
        assert {name: call.kwargs.get(name) for name in expected_options} == expected_options

    @parameterized.expand(
        [
            ("write_options", "&retryWrites=false&w=majority&journal=true"),
            ("pool_options", "&maxPoolSize=1&minPoolSize=1&maxIdleTimeMS=1"),
            ("tls_turned_off", "&tls=false&ssl=false"),
            ("server_selection_timeout", "&serverSelectionTimeoutMS=1"),
            ("uuid_representation", "&uuidRepresentation=pythonLegacy"),
            ("ca_file", "&tlsCAFile=ca.pem"),
            ("invalid_read_preference_tags", "&readPreferenceTags=dcny"),
            ("invalid_read_preference", "&readPreference=bogus"),
            ("invalid_boolean", "&directConnection=maybe"),
            # pymongo splits options on whitespace when the string has no `&` or `;`, but the client
            # never gets the options, so the text after the space is only part of the `tls` value.
            ("mechanism_after_a_space", " authMechanism=MONGODB-OIDC"),
            ("file_option_after_a_newline", "\ntlsCertificateKeyFile=c.pem"),
        ]
    )
    def test_an_option_off_the_allowlist_or_with_an_invalid_value_has_no_effect_on_the_client(
        self, _name, options_after_tls
    ):
        # The URL sets tls=true, but the rule only matches it before `&` or the closing quote.
        # nosemgrep: trailofbits.generic.mongodb-insecure-transport.mongodb-insecure-transport
        call = self._client_call(f"mongodb://user:pw@db.example.com/db?tls=true{options_after_tls}")
        plain_call = self._client_call("mongodb://user:pw@db.example.com/db?tls=true")

        # The selector and the listener are new objects on each call, so they never compare equal.
        per_call = {"server_selector", "event_listeners"}
        kwargs = {name: value for name, value in call.kwargs.items() if name not in per_call}
        plain_kwargs = {name: value for name, value in plain_call.kwargs.items() if name not in per_call}
        assert (call.args, kwargs) == (plain_call.args, plain_kwargs)

    @parameterized.expand(
        [
            (
                "all_but_tls_insecure",
                "replicaSet=rs0&directConnection=false&loadBalanced=false&readPreference=secondary"
                "&readPreferenceTags=dc:ny&maxStalenessSeconds=120&authSource=admin&authMechanism=SCRAM-SHA-256"
                "&appName=import&tlsAllowInvalidHostnames=true&tlsAllowInvalidCertificates=true"
                "&connectTimeoutMS=5000&socketTimeoutMS=5000&readConcernLevel=majority&compressors=zlib"
                "&zlibCompressionLevel=5&timeoutMS=60000",
            ),
            # pymongo refuses tlsInsecure together with the two options it implies.
            ("tls_insecure", "tlsInsecure=true"),
        ]
    )
    def test_the_client_reads_every_allowed_option_as_pymongo_reads_it_from_the_string(self, _name, options):
        connection_string = f"mongodb://user:pw@db.example.com/db?tls=true&{options}"
        call = self._client_call(connection_string)

        client: MongoClient = MongoClient(*call.args, **{**call.kwargs, "connect": False})
        reference: MongoClient = MongoClient(connection_string, connect=False, tls=True)
        try:
            read = {name.lower(): value for name, value in client.options._options.items()}
            expected = {name.lower(): value for name, value in reference.options._options.items()}
            assert {name: read.get(name) for name in expected} == expected
        finally:
            client.close()
            reference.close()

    @parameterized.expand(
        [
            ("revocation_list", "&tlsCRLFile=crl.pem"),
            ("client_certificate", "&tlscertificatekeyfile=c.pem"),
            ("oidc", "&authMechanism=MONGODB-OIDC"),
            ("aws", "&authMechanism=MONGODB-AWS"),
            ("x509", "&authMechanism=MONGODB-X509"),
            ("gssapi", "&authMechanism=GSSAPI"),
            ("plain", "&authMechanism=PLAIN"),
            ("mechanism_in_mixed_case", "&AUTHMECHANISM=mongodb-oidc"),
            ("mechanism_percent_encoded", "&authMechanism=MONGODB%2DOIDC"),
            ("mechanism_repeated", "&authMechanism=MONGODB-OIDC&authMechanism=SCRAM-SHA-256"),
            ("mechanism_after_a_semicolon", ";authMechanism=MONGODB-OIDC"),
            ("mechanism_properties_alone", "&authMechanismProperties=SERVICE_NAME:mongodb"),
            ("mechanism_properties_in_mixed_case", "&AuthMechanismProperties=SERVICE_NAME:mongodb"),
            (
                "mechanism_properties_with_password_mechanism",
                "&authMechanism=SCRAM-SHA-256&authMechanismProperties=SERVICE_NAME:mongodb",
            ),
        ]
    )
    def test_an_unsupported_option_stops_the_sync_before_the_client_opens(self, _name, options_after_tls):
        with patch(f"{_MONGO_MODULE}.MongoClient") as client_class:
            with pytest.raises(UnsupportedConnectionOptionError) as raised:
                # The URL sets tls=true, but the rule only matches it before `&` or the closing quote.
                # nosemgrep: trailofbits.generic.mongodb-insecure-transport.mongodb-insecure-transport
                with mongo_client(f"mongodb://user:pw@db.example.com/db?tls=true{options_after_tls}", team_id=1):
                    pass

        client_class.assert_not_called()
        assert error_message_matches(str(raised.value), MongoDBSource().get_non_retryable_errors())

    def test_a_srv_string_still_resolves_its_hosts_and_txt_options(self):
        resolver = MagicMock()
        # A closed local port, so the monitor that the client starts gets no answer from any network.
        resolver.return_value.get_hosts.return_value = [("127.0.0.1", 1)]
        resolver.return_value.get_options.return_value = "replicaSet=atlas-rs&authSource=admin"
        with patch("pymongo.synchronous.uri_parser._SrvResolver", resolver):
            with mongo_client("mongodb+srv://user:pw@cluster0.example.com/app?retryWrites=true", team_id=1) as client:
                replica_set_name = client.options.replica_set_name

        assert resolver.call_args.args[0] == "cluster0.example.com"
        assert replica_set_name == "atlas-rs"

    def test_a_srv_string_keeps_its_service_name_and_host_limit(self):
        resolver = MagicMock()
        resolver.return_value.get_hosts.return_value = [("127.0.0.1", 1)]
        resolver.return_value.get_options.return_value = ""
        with patch("pymongo.synchronous.uri_parser._SrvResolver", resolver):
            with mongo_client(
                "mongodb+srv://user:pw@cluster0.example.com/app?srvServiceName=analytics&srvMaxHosts=1", team_id=1
            ):
                pass

        # The resolver compares the limit with a host count, so the string "1" would fail there.
        assert resolver.call_args.args[2:4] == ("analytics", 1)

    def test_a_srv_string_cannot_ask_for_a_direct_connection(self):
        with patch(f"{_MONGO_MODULE}.MongoClient") as client_class:
            with pytest.raises(ConfigurationError, match="directConnection=true"):
                with mongo_client("mongodb+srv://user:pw@cluster0.example.com/app?directConnection=true", team_id=1):
                    pass

        client_class.assert_not_called()

    def test_a_dns_txt_record_cannot_add_an_authentication_mechanism(self):
        resolver = MagicMock()
        resolver.return_value.get_hosts.return_value = [("db.example.com", 27017)]
        resolver.return_value.get_options.return_value = "authMechanism=MONGODB-OIDC"
        with patch("pymongo.synchronous.uri_parser._SrvResolver", resolver):
            with pytest.raises(ConfigurationError, match="Only authSource, replicaSet, and loadBalanced"):
                with mongo_client("mongodb+srv://user:pw@cluster.example.com/db", team_id=1):
                    pass

    def test_socket_timeout_error_is_retryable(self):
        # pymongo's NetworkTimeout wording when a socket read reaches `socketTimeoutMS`.
        message = (
            "db.example.com:27017: timed out (configured timeouts: socketTimeoutMS: 600000.0ms, "
            "connectTimeoutMS: 10000.0ms)"
        )
        source = MongoDBSource()

        assert error_message_matches(message, source.get_retryable_errors())
        assert not error_message_matches(message, {**Any_Source_Errors, **source.get_non_retryable_errors()})
