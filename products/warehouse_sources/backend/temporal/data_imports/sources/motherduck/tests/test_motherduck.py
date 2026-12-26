import pytest
from unittest.mock import MagicMock, patch

import duckdb
import pyarrow as pa

from products.warehouse_sources.backend.temporal.data_imports.sources.common.base import error_message_matches
from products.warehouse_sources.backend.temporal.data_imports.sources.common.sql.predicates import (
    ColumnTypeCategory,
    ValidatedRowFilter,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.common.typings import SourceInputs
from products.warehouse_sources.backend.temporal.data_imports.sources.generated_configs.motherduck import (
    MotherduckSourceConfig,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.motherduck.motherduck import (
    DUCKDB_LOCAL_CONFIG,
    MotherDuckConnectionError,
    MotherDuckImplementation,
    _duplicate_primary_keys_query,
    build_motherduck_connection_string,
    connect,
    filter_motherduck_incremental_fields,
    translate_motherduck_error,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.motherduck.source import MotherduckSource
from products.warehouse_sources.backend.types import ExternalDataSchemaSyncType, IncrementalFieldType

_SERVICE_UNAVAILABLE_ERROR = (
    'Invalid Input Error: Initialization function "motherduck_duckdb_cpp_init" failed: '
    "Request failed: Could not connect to MotherDuck. Please try again later"
)

_INTERNAL_SERVER_ERROR = (
    "Invalid Error: You've encountered an internal MotherDuck error. You can help us diagnose "
    "and fix the issue by contacting support via slack, in-app chat, or support@motherduck.com "
    "and referencing error ID: deadbeef."
)

_CONNECT_PATH = "duckdb.connect"


def _make_config(**overrides) -> MotherduckSourceConfig:
    defaults: dict = {"access_token": "md-token", "database": "my_db", "schema": "analytics"}
    defaults.update(overrides)
    return MotherduckSourceConfig.from_dict(defaults)


def _make_inputs(schema_name: str = "users", **overrides) -> SourceInputs:
    defaults: dict = {
        "schema_name": schema_name,
        "schema_id": "schema-id",
        "source_id": "source-id",
        "team_id": 1,
        "should_use_incremental_field": False,
        "db_incremental_field_last_value": None,
        "db_incremental_field_earliest_value": None,
        "incremental_field": None,
        "incremental_field_type": None,
        "job_id": "job-id",
        "logger": MagicMock(),
        "reset_pipeline": False,
    }
    defaults.update(overrides)
    return SourceInputs(**defaults)


def _conn() -> MagicMock:
    """A DuckDB-shaped connection: `execute()` returns the connection itself."""
    conn = MagicMock()
    conn.execute.return_value = conn
    conn.fetchall.return_value = []
    conn.fetchone.return_value = None
    return conn


@pytest.fixture
def impl() -> MotherDuckImplementation:
    return MotherDuckImplementation()


class TestMotherDuck:
    # ------------------------------------------------------------------
    # Connection string
    # ------------------------------------------------------------------

    @pytest.mark.parametrize(
        "database",
        [
            # Anything that could append its own connection parameters or split the DSN.
            "my_db?motherduck_token=attacker",
            "my_db&motherduck_token=attacker",
            "my db",
            "my_db#frag",
            "my/db",
        ],
    )
    def test_connection_string_rejects_unsafe_database_names(self, database):
        with pytest.raises(ValueError):
            build_motherduck_connection_string(database, "md-token")

    def test_connection_string_requires_a_token(self):
        with pytest.raises(ValueError):
            build_motherduck_connection_string("my_db", "")

    @pytest.mark.parametrize(
        "raw,expected_fragment",
        [
            ("UNAUTHENTICATED: jwt expired", "Invalid MotherDuck token"),
            (
                "Error: You've reached the daily compute limit for this plan. Upgrade to get more capacity.",
                "reached its compute limit",
            ),
            ("Catalog Error: Table with name nope does not exist", "Can't find that database or schema"),
            (_SERVICE_UNAVAILABLE_ERROR, "MotherDuck is temporarily unavailable"),
            (_INTERNAL_SERVER_ERROR, "MotherDuck is temporarily unavailable"),
            # Unmapped errors surface their first line only (DuckDB appends candidate/hint blocks).
            ("Parser Error: syntax error at or near\nCandidate bindings: ...", "Parser Error: syntax error at or near"),
        ],
    )
    def test_translate_error_maps_driver_failures_to_user_messages(self, raw, expected_fragment):
        assert expected_fragment in translate_motherduck_error(Exception(raw))

    # ------------------------------------------------------------------
    # Incremental field types
    # ------------------------------------------------------------------

    @pytest.mark.parametrize(
        "data_type,expected",
        [
            ("TIMESTAMP", IncrementalFieldType.Timestamp),
            ("TIMESTAMP WITH TIME ZONE", IncrementalFieldType.Timestamp),
            ("TIMESTAMP_NS", IncrementalFieldType.Timestamp),
            ("DATE", IncrementalFieldType.Date),
            ("BIGINT", IncrementalFieldType.Numeric),
            ("INTEGER", IncrementalFieldType.Numeric),
            ("HUGEINT", IncrementalFieldType.Numeric),
            ("UBIGINT", IncrementalFieldType.Numeric),
            # DuckDB reports the parameterized form, so an equality match would drop these.
            ("DECIMAL(18,3)", IncrementalFieldType.Numeric),
        ],
    )
    def test_incremental_filter_picks_up_supported_types(self, data_type, expected):
        assert filter_motherduck_incremental_fields([("c", data_type, True)]) == [("c", expected, True)]

    # ------------------------------------------------------------------
    # connect()
    # ------------------------------------------------------------------

    def test_config_redirects_extension_storage_off_the_home_directory(self):
        # `home_directory` alone leaves extension storage at `~/.duckdb`, so it needs its own key.
        assert DUCKDB_LOCAL_CONFIG["extension_directory"] != DUCKDB_LOCAL_CONFIG["home_directory"]
        assert DUCKDB_LOCAL_CONFIG["extension_directory"].startswith(DUCKDB_LOCAL_CONFIG["home_directory"])

    def test_connect_closes_on_error(self, impl):
        with patch(_CONNECT_PATH) as mock_connect:
            with pytest.raises(RuntimeError):
                with impl.connect(_make_config()):
                    raise RuntimeError("boom")
            mock_connect.return_value.close.assert_called_once()

    # ------------------------------------------------------------------
    # Listing
    # ------------------------------------------------------------------

    @pytest.mark.parametrize("blank", ["", "   ", None])
    def test_get_columns_blank_database_spans_catalogs_fully_qualified(self, impl, blank):
        conn = _conn()
        conn.fetchall.return_value = [
            ("warehouse", "sales", "users", "id", "BIGINT", "NO"),
            ("staging", "sales", "users", "id", "BIGINT", "NO"),
        ]
        result = impl.get_columns(conn, _make_config(database=blank, schema=""), names=None)
        # Same schema and table in two catalogs must stay distinct.
        assert set(result.keys()) == {"warehouse.sales.users", "staging.sales.users"}

    def test_get_columns_filters_by_names(self, impl):
        conn = _conn()
        conn.fetchall.return_value = [
            ("my_db", "analytics", "users", "id", "BIGINT", "NO"),
            ("my_db", "analytics", "orders", "id", "BIGINT", "NO"),
        ]
        assert list(impl.get_columns(conn, _make_config(), names=["users"]).keys()) == ["users"]

    def test_get_columns_qualified_name_falls_back_to_bare_discovery_key(self, impl):
        # Mid-migration a row may be requested qualified while a configured-schema source still
        # discovers it bare — keep the requested (qualified) key, mapped to the bare columns.
        conn = _conn()
        conn.fetchall.return_value = [("my_db", "analytics", "users", "id", "BIGINT", "NO")]
        result = impl.get_columns(conn, _make_config(schema="analytics"), names=["analytics.users"])
        assert result == {"analytics.users": [("id", "BIGINT", False)]}

    def test_get_primary_keys_routes_to_qualified_display_names(self, impl):
        conn = _conn()
        conn.fetchall.return_value = [
            ("my_db", "analytics", "users", ["id"]),
            ("my_db", "sales", "users", ["uuid"]),
        ]
        out = impl.get_primary_keys(conn, _make_config(schema=""), tables=["analytics.users", "sales.users"])
        assert out == {"analytics.users": ["id"], "sales.users": ["uuid"]}

    def test_get_primary_keys_swallows_failure(self, impl):
        # Discovery must keep working without keys — the base falls back to an `id` column.
        conn = _conn()
        conn.execute.side_effect = Exception("Catalog Error: duckdb_constraints does not exist")
        assert impl.get_primary_keys(conn, _make_config(), tables=["users"]) == {"users": None}

    def test_get_row_counts_reads_catalog_estimates(self, impl):
        conn = _conn()
        conn.fetchall.return_value = [
            ("my_db", "analytics", "users", 1_200),
            ("my_db", "analytics", "orders", None),
            ("my_db", "analytics", "unrequested", 5),
        ]
        out = impl.get_row_counts(conn, _make_config(), tables=["users", "orders"])
        assert out == {"users": 1_200, "orders": None}

    def test_get_row_counts_swallows_failure(self, impl):
        conn = _conn()
        conn.execute.side_effect = Exception("Catalog Error: duckdb_tables does not exist")
        assert impl.get_row_counts(conn, _make_config(), tables=["users"]) == {"users": None}

    def test_get_source_metadata_account_wide_stamps_each_rows_catalog(self, impl):
        # Without a per-row catalog the pipeline could not tell which database to `USE`.
        meta = impl.get_source_metadata(
            MagicMock(),
            _make_config(database="", schema=""),
            tables=["warehouse.sales.users", "staging.sales.users"],
        )
        assert meta.catalog_by_table == {"warehouse.sales.users": "warehouse", "staging.sales.users": "staging"}
        assert meta.schema_by_table == {"warehouse.sales.users": "sales", "staging.sales.users": "sales"}
        assert meta.table_name_by_table == {"warehouse.sales.users": "users", "staging.sales.users": "users"}

    @pytest.mark.parametrize("rows", [[], [(None,)], [([],)]])
    def test_get_primary_keys_for_table_returns_none_without_a_key(self, impl, rows):
        conn = _conn()
        conn.fetchall.return_value = rows
        assert impl.get_primary_keys_for_table(conn, "analytics", "users") is None

    def test_get_primary_keys_for_table_returns_none_when_lookup_fails(self, impl):
        # A failing lookup must degrade to None so the pipeline falls back instead of crashing.
        conn = _conn()
        conn.execute.side_effect = Exception("Catalog Error")
        assert impl.get_primary_keys_for_table(conn, "analytics", "users") is None

    # ------------------------------------------------------------------
    # build_pipeline
    # ------------------------------------------------------------------

    def _pipeline_mocks(self, primary_key_rows, rows_to_sync, batches):
        metadata_conn = _conn()
        metadata_conn.fetchall.return_value = primary_key_rows
        metadata_conn.fetchone.return_value = (rows_to_sync,)

        streaming_conn = _conn()
        schema = batches[0].schema
        streaming_conn.to_arrow_reader.return_value = pa.RecordBatchReader.from_batches(schema, batches)
        return metadata_conn, streaming_conn

    def test_build_pipeline_account_wide_row_switches_to_its_own_catalog(self, impl):
        metadata_conn, streaming_conn = self._pipeline_mocks([(["id"],)], 1, [pa.RecordBatch.from_pydict({"id": [1]})])

        with patch(_CONNECT_PATH, side_effect=[metadata_conn, streaming_conn]):
            response = impl.build_pipeline(
                _make_config(database="", schema=""), _make_inputs(schema_name="warehouse.sales.users")
            )
            assert response.name == "warehouse_sales_users"
            list(response.items())

        # The catalog is pinned per row, so the table reference itself stays two-part.
        assert metadata_conn.execute.call_args_list[0].args[0] == 'USE "warehouse"'
        assert 'FROM "sales"."users"' in streaming_conn.execute.call_args.args[0]

    @pytest.mark.parametrize(
        ("incremental", "expected_order_by"),
        [(True, 'ORDER BY "updated_at" ASC'), (False, None)],
        ids=["incremental", "full_refresh"],
    )
    def test_build_pipeline_claims_ascending_order_only_for_the_incremental_read(
        self, impl, incremental, expected_order_by
    ):
        metadata_conn, streaming_conn = self._pipeline_mocks([(["id"],)], 1, [pa.RecordBatch.from_pydict({"id": [1]})])
        inputs = _make_inputs(
            should_use_incremental_field=incremental,
            incremental_field="updated_at" if incremental else None,
            incremental_field_type=IncrementalFieldType.Timestamp if incremental else None,
            db_incremental_field_last_value="2025-01-01T00:00:00" if incremental else None,
        )

        with patch(_CONNECT_PATH, side_effect=[metadata_conn, streaming_conn]):
            response = impl.build_pipeline(_make_config(), inputs)
            list(response.items())

        sql = streaming_conn.execute.call_args.args[0]
        if expected_order_by:
            assert sql.endswith(expected_order_by)
        else:
            assert "ORDER BY" not in sql
        assert response.sort_mode == ("asc" if incremental else None)

    def test_build_pipeline_rejects_an_unresolvable_catalog(self, impl):
        # Account-wide with nothing naming a catalog: `USE` would be a guess, and the sync would
        # silently read whichever database DuckDB happens to resolve to.
        with patch(_CONNECT_PATH) as mock_connect:
            with pytest.raises(ValueError):
                impl.build_pipeline(_make_config(database=""), _make_inputs(schema_name="users"))
            mock_connect.assert_not_called()

    def test_build_pipeline_rejects_an_unresolvable_namespace(self, impl):
        # A blank config namespace plus a bare row name leaves nothing to qualify the table with,
        # and an unqualified `FROM users` would silently read whichever schema DuckDB resolves to.
        with patch(_CONNECT_PATH) as mock_connect:
            with pytest.raises(ValueError):
                impl.build_pipeline(_make_config(schema=""), _make_inputs(schema_name="users"))
            mock_connect.assert_not_called()

    # ------------------------------------------------------------------
    # Duplicate primary keys
    # ------------------------------------------------------------------

    def _duplicate_key_pipeline(self, impl, *, declared_key_rows, probe_row, inputs=None):
        """Run `build_pipeline` for one incremental table against a mocked connection.

        `get_rows_to_sync` consumes the first `fetchone()`; the duplicate-key probe gets the next.
        """
        metadata_conn, streaming_conn = self._pipeline_mocks(
            declared_key_rows, 1, [pa.RecordBatch.from_pydict({"id": [1]})]
        )
        metadata_conn.fetchone.side_effect = [(1,), probe_row]
        inputs = inputs or _make_inputs(
            should_use_incremental_field=True,
            incremental_field="updated_at",
            incremental_field_type=IncrementalFieldType.Timestamp,
            db_incremental_field_last_value="2025-01-01T00:00:00",
            sync_type=ExternalDataSchemaSyncType.INCREMENTAL,
        )
        with patch(_CONNECT_PATH, side_effect=[metadata_conn, streaming_conn]):
            response = impl.build_pipeline(_make_config(), inputs)
        return response, metadata_conn

    @staticmethod
    def _probe_calls(conn) -> list[str]:
        return [call.args[0] for call in conn.execute.call_args_list if "HAVING count(*) > 1" in call.args[0]]

    def test_incremental_sync_probes_an_undeclared_key_and_reports_duplicates(self, impl):
        # The `id` guess (or a key the customer picked) has no constraint behind it, so a merge on it
        # can drop rows without saying so. This is the whole point of the flag.
        inputs = _make_inputs(
            should_use_incremental_field=True,
            incremental_field="updated_at",
            incremental_field_type=IncrementalFieldType.Timestamp,
            db_incremental_field_last_value="2025-01-01T00:00:00",
            sync_type=ExternalDataSchemaSyncType.INCREMENTAL,
            primary_keys=["id"],
        )
        response, conn = self._duplicate_key_pipeline(impl, declared_key_rows=[], probe_row=(1,), inputs=inputs)

        assert response.has_duplicate_primary_keys is True
        assert response.verified_primary_keys is None
        assert len(self._probe_calls(conn)) == 1

    def test_a_declared_primary_key_is_not_probed(self, impl):
        # DuckDB enforces PRIMARY KEY, so a key the constraint backs needs no scan of the table.
        response, conn = self._duplicate_key_pipeline(impl, declared_key_rows=[(["id"],)], probe_row=(1,))

        assert self._probe_calls(conn) == []
        assert response.has_duplicate_primary_keys is False
        assert response.primary_keys == ["id"]

    def test_a_stored_key_that_differs_from_the_declared_one_is_probed(self, impl):
        inputs = _make_inputs(
            should_use_incremental_field=True,
            incremental_field="updated_at",
            incremental_field_type=IncrementalFieldType.Timestamp,
            db_incremental_field_last_value="2025-01-01T00:00:00",
            sync_type=ExternalDataSchemaSyncType.INCREMENTAL,
            primary_keys=["email"],
        )
        response, conn = self._duplicate_key_pipeline(
            impl, declared_key_rows=[(["id"],)], probe_row=(1,), inputs=inputs
        )

        probe = self._probe_calls(conn)[0]
        assert '"email"' in probe
        assert response.primary_keys == ["email"]
        assert response.has_duplicate_primary_keys is True

    def test_a_full_probe_that_finds_nothing_marks_the_key_verified(self, impl):
        inputs = _make_inputs(
            should_use_incremental_field=True,
            incremental_field="updated_at",
            incremental_field_type=IncrementalFieldType.Timestamp,
            db_incremental_field_last_value="2025-01-01T00:00:00",
            sync_type=ExternalDataSchemaSyncType.INCREMENTAL,
            primary_keys=["id"],
        )
        response, conn = self._duplicate_key_pipeline(impl, declared_key_rows=[], probe_row=None, inputs=inputs)

        assert response.has_duplicate_primary_keys is False
        assert response.verified_primary_keys == ["id"]
        # A full probe reads the whole table: no window, so no join against the run's rows.
        assert "JOIN" not in self._probe_calls(conn)[0]

    def test_a_verified_key_probes_only_the_rows_the_run_reads(self, impl):
        # Scanning the whole table on every sync would be a GROUP BY per run on the customer's
        # MotherDuck compute. Once the key is proven, only the rows this run brings in need it.
        inputs = _make_inputs(
            should_use_incremental_field=True,
            incremental_field="updated_at",
            incremental_field_type=IncrementalFieldType.Timestamp,
            db_incremental_field_last_value="2025-01-01T00:00:00",
            sync_type=ExternalDataSchemaSyncType.INCREMENTAL,
            primary_keys=["id"],
            verified_primary_keys=["id"],
        )
        response, conn = self._duplicate_key_pipeline(impl, declared_key_rows=[], probe_row=None, inputs=inputs)

        probe = self._probe_calls(conn)[0]
        assert "JOIN (SELECT DISTINCT" in probe
        assert '"updated_at" >' in probe
        assert response.has_duplicate_primary_keys is False
        # The key was proven by an earlier run, and this probe did not re-prove it.
        assert response.verified_primary_keys is None

    def test_an_append_sync_never_probes(self, impl):
        # An append writes every row it reads, so a repeated key is not a merge problem.
        inputs = _make_inputs(
            should_use_incremental_field=True,
            incremental_field="updated_at",
            incremental_field_type=IncrementalFieldType.Timestamp,
            db_incremental_field_last_value="2025-01-01T00:00:00",
            sync_type=ExternalDataSchemaSyncType.APPEND,
            primary_keys=["id"],
        )
        response, conn = self._duplicate_key_pipeline(impl, declared_key_rows=[], probe_row=(1,), inputs=inputs)

        assert self._probe_calls(conn) == []
        assert response.has_duplicate_primary_keys is False

    def test_an_unexpected_probe_failure_assumes_the_key_repeats(self, impl):
        # Fail safe: a merge on a key that might repeat loses rows silently, so the loud answer wins.
        inputs = _make_inputs(
            should_use_incremental_field=True,
            incremental_field="updated_at",
            incremental_field_type=IncrementalFieldType.Timestamp,
            db_incremental_field_last_value="2025-01-01T00:00:00",
            sync_type=ExternalDataSchemaSyncType.INCREMENTAL,
            primary_keys=["id"],
        )
        metadata_conn, streaming_conn = self._pipeline_mocks([], 1, [pa.RecordBatch.from_pydict({"id": [1]})])
        metadata_conn.fetchone.side_effect = [(1,), None]

        def _execute(sql, *args):
            if "HAVING count(*) > 1" in sql:
                raise duckdb.Error("Parser Error: something DuckDB has never seen")
            return metadata_conn

        metadata_conn.execute.side_effect = _execute
        with patch(_CONNECT_PATH, side_effect=[metadata_conn, streaming_conn]):
            response = impl.build_pipeline(_make_config(), inputs)

        assert response.has_duplicate_primary_keys is True

    @pytest.mark.parametrize(
        "error",
        [
            duckdb.OutOfMemoryException("Out of Memory Error: failed to allocate data of size 64.0 KiB"),
            duckdb.Error("Permission Error: cannot read table users"),
            duckdb.Error(_SERVICE_UNAVAILABLE_ERROR),
        ],
        ids=["out_of_memory", "permission_denied", "motherduck_outage"],
    )
    def test_a_probe_that_could_not_compare_rows_leaves_the_key_unverified(self, impl, error):
        # These say nothing about the key, and pausing the table would blame the customer's key for
        # a limit that has nothing to do with it.
        inputs = _make_inputs(
            should_use_incremental_field=True,
            incremental_field="updated_at",
            incremental_field_type=IncrementalFieldType.Timestamp,
            db_incremental_field_last_value="2025-01-01T00:00:00",
            sync_type=ExternalDataSchemaSyncType.INCREMENTAL,
            primary_keys=["id"],
        )
        metadata_conn, streaming_conn = self._pipeline_mocks([], 1, [pa.RecordBatch.from_pydict({"id": [1]})])
        metadata_conn.fetchone.side_effect = [(1,), None]

        def _execute(sql, *args):
            if "HAVING count(*) > 1" in sql:
                raise error
            return metadata_conn

        metadata_conn.execute.side_effect = _execute
        with patch(_CONNECT_PATH, side_effect=[metadata_conn, streaming_conn]):
            response = impl.build_pipeline(_make_config(), inputs)

        assert response.has_duplicate_primary_keys is False
        assert response.verified_primary_keys is None

    # ------------------------------------------------------------------
    # Source-level behavior
    # ------------------------------------------------------------------

    @pytest.fixture
    def source(self) -> MotherduckSource:
        return MotherduckSource()

    @pytest.mark.parametrize(
        "driver_error",
        [
            "Invalid Input Error: bad connection option",
            "Invalid Input Error: bad connection option, please try again later",
        ],
        ids=["bad_option", "generic_try_again_phrase"],
    )
    def test_connection_failure_is_non_retryable_end_to_end(self, source, driver_error):
        # Reproduces the real path: `connect()` wraps and translates the driver error before
        # raising, so the non-retryable match has to run against that translated text, not the
        # raw DuckDB error class. A key that only matches the raw class (as this dict used to)
        # would let a bad database name or malformed token retry indefinitely.
        with patch(_CONNECT_PATH, side_effect=duckdb.Error(driver_error)):
            with pytest.raises(MotherDuckConnectionError) as exc_info:
                connect("md-token", "my_db")

        assert error_message_matches(str(exc_info.value), source.get_non_retryable_errors())

    @pytest.mark.parametrize(
        "driver_error",
        [_SERVICE_UNAVAILABLE_ERROR, _INTERNAL_SERVER_ERROR],
        ids=["connect_time_outage", "internal_server_error_mid_query"],
    )
    def test_service_outages_keep_retrying(self, source, driver_error):
        # The import activity consults the non-retryable set first, so an outage has to miss that
        # set entirely or it stops the sync and asks the owner to check credentials they can't fix.
        # `get_rows` raises the internal-server-error wording directly (it never passes through
        # `connect()`'s translation), so classification has to match the raw driver text too.
        assert not error_message_matches(driver_error, source.get_non_retryable_errors())
        assert error_message_matches(driver_error, source.get_retryable_errors())
        assert error_message_matches(driver_error, source.get_retry_exhausted_errors())

    @pytest.mark.parametrize(
        "driver_error",
        [_SERVICE_UNAVAILABLE_ERROR, _INTERNAL_SERVER_ERROR],
        ids=["connect_time_outage", "internal_server_error_mid_query"],
    )
    def test_an_outage_stays_retryable_once_connect_has_translated_it(self, source, driver_error):
        # `connect()` replaces the driver text with our own copy, so classification runs against
        # that copy for any failure raised while opening a connection.
        with patch(_CONNECT_PATH, side_effect=duckdb.Error(driver_error)):
            with pytest.raises(MotherDuckConnectionError) as exc_info:
                connect("md-token", "my_db")

        assert not error_message_matches(str(exc_info.value), source.get_non_retryable_errors())
        assert error_message_matches(str(exc_info.value), source.get_retryable_errors())

    @pytest.mark.parametrize(
        "message,expect_non_retryable",
        [
            (
                "Out of Memory Error: failed to offload data block of size 256.0 KiB "
                "(244.0 GiB/244.0 GiB used).\n\nConsider using a larger duckling size than Standard "
                "or optimizing your query to reduce memory usage.",
                True,
            ),
            (
                # DuckDB's own local `memory_limit` (`DUCKDB_LOCAL_CONFIG`) raises the identical
                # exception class for a failure entirely inside our worker, carrying no duckling
                # guidance. Must not be blamed on the customer's MotherDuck account.
                "Out of Memory Error: failed to allocate data of size 64.0 KiB (2.0 GiB/2.0 GiB used).",
                False,
            ),
        ],
        ids=["remote_duckling_exhausted", "local_worker_allocation_failure"],
    )
    def test_out_of_memory_classification_depends_on_where_it_happened(
        self, impl, source, message, expect_non_retryable
    ):
        # Reproduces the real path: `get_rows` raises the driver exception uncaught (it runs
        # outside `connect()`'s translation), so classification has to match what actually
        # reaches the activity, not a hand-written string read back against the error map.
        metadata_conn, streaming_conn = self._pipeline_mocks([(["id"],)], 1, [pa.RecordBatch.from_pydict({"id": [1]})])
        streaming_conn.to_arrow_reader.side_effect = duckdb.OutOfMemoryException(message)

        with patch(_CONNECT_PATH, side_effect=[metadata_conn, streaming_conn]):
            response = impl.build_pipeline(_make_config(), _make_inputs(schema_name="users"))
            with pytest.raises(duckdb.OutOfMemoryException) as exc_info:
                list(response.items())

        assert error_message_matches(str(exc_info.value), source.get_non_retryable_errors()) is expect_non_retryable

    def test_validate_credentials_requires_an_access_token(self, source):
        ok, message = source.validate_credentials(_make_config(access_token=""), team_id=1)
        assert ok is False
        assert message is not None and "access token" in message

    @pytest.mark.parametrize("database", ["", "   ", None])
    def test_validate_credentials_accepts_a_blank_database(self, source, database):
        # Blank means "every database in the account", so it must not be rejected up front.
        with patch.object(MotherduckSource, "get_schemas", return_value=[]):
            ok, message = source.validate_credentials(_make_config(database=database), team_id=1)
        assert ok is True
        assert message is None

    @pytest.mark.parametrize(
        "error,expected_fragment",
        [
            (Exception("IO Error: MotherDuck token is invalid"), "access token"),
            (Exception("Catalog Error: Database with name nope does not exist!"), "database and schema names"),
            (Exception("Binder Error: Referenced column not found"), "rejected the query"),
            (Exception("Invalid Input Error: bad option"), "connection details"),
            (Exception(_SERVICE_UNAVAILABLE_ERROR), "MotherDuck is temporarily unavailable"),
            (ValueError("Invalid MotherDuck database name: 'my db'"), "Invalid MotherDuck database name"),
            (Exception("something totally unexpected"), "Could not connect to MotherDuck"),
        ],
    )
    def test_validate_credentials_maps_connection_errors(self, source, error, expected_fragment):
        with patch.object(MotherduckSource, "get_schemas", side_effect=error):
            ok, message = source.validate_credentials(_make_config(), team_id=1)
        assert ok is False
        assert message is not None and expected_fragment in message


class TestDuplicatePrimaryKeysQuery:
    """The probe's SQL runs against a real DuckDB, so its behavior is checked, not just its shape."""

    @staticmethod
    def _conn(rows) -> duckdb.DuckDBPyConnection:
        conn = duckdb.connect(":memory:")
        conn.execute("CREATE SCHEMA analytics")
        conn.execute("CREATE TABLE analytics.users (id BIGINT, email VARCHAR, updated_at TIMESTAMP, plan VARCHAR)")
        conn.executemany("INSERT INTO analytics.users VALUES (?, ?, ?, ?)", rows)
        return conn

    def test_the_full_probe_finds_a_repeated_key(self):
        conn = self._conn([(1, "a@x.com", "2025-01-01 00:00:00", "pro"), (2, "a@x.com", "2025-01-02 00:00:00", "pro")])
        sql, params = _duplicate_primary_keys_query("analytics", "users", ["email"])
        assert conn.execute(sql, params).fetchone() is not None

    def test_the_full_probe_passes_a_unique_key(self):
        conn = self._conn([(1, "a@x.com", "2025-01-01 00:00:00", "pro"), (2, "b@x.com", "2025-01-02 00:00:00", "pro")])
        sql, params = _duplicate_primary_keys_query("analytics", "users", ["email"])
        assert conn.execute(sql, params).fetchone() is None

    def test_a_composite_key_is_only_a_duplicate_when_every_column_matches(self):
        conn = self._conn(
            [
                (1, "a@x.com", "2025-01-01 00:00:00", "pro"),
                (2, "a@x.com", "2025-01-01 00:00:00", "pro"),
                (3, "a@x.com", "2025-01-01 00:00:00", "free"),
            ]
        )
        sql, params = _duplicate_primary_keys_query("analytics", "users", ["email", "plan"])
        assert conn.execute(sql, params).fetchone() is not None

        sql, params = _duplicate_primary_keys_query("analytics", "users", ["email", "plan", "id"])
        assert conn.execute(sql, params).fetchone() is None

    def test_the_windowed_probe_counts_rows_an_earlier_run_wrote(self):
        # The regression the window exists for: the run reads one row, but the key it brings in
        # already exists from an earlier run, so the merge would collapse two source rows into one.
        conn = self._conn([(1, "a@x.com", "2025-01-01 00:00:00", "pro"), (2, "a@x.com", "2025-01-03 00:00:00", "pro")])
        sql, params = _duplicate_primary_keys_query(
            "analytics", "users", ["email"], incremental_window=("updated_at", ">", "2025-01-02 00:00:00")
        )
        assert conn.execute(sql, params).fetchone() is not None

    def test_the_windowed_probe_ignores_keys_only_outside_the_window(self):
        # A duplicate wholly before the window belongs to rows this run does not touch.
        conn = self._conn(
            [
                (1, "a@x.com", "2025-01-01 00:00:00", "pro"),
                (2, "a@x.com", "2025-01-01 00:00:00", "pro"),
                (3, "b@x.com", "2025-01-03 00:00:00", "pro"),
            ]
        )
        sql, params = _duplicate_primary_keys_query(
            "analytics", "users", ["email"], incremental_window=("updated_at", ">", "2025-01-02 00:00:00")
        )
        assert conn.execute(sql, params).fetchone() is None

    def test_a_null_key_repeats(self):
        # GROUP BY treats NULLs as equal and so does the merge; a plain `=` join would miss these.
        conn = self._conn([(1, None, "2025-01-01 00:00:00", "pro"), (2, None, "2025-01-03 00:00:00", "pro")])
        sql, params = _duplicate_primary_keys_query(
            "analytics", "users", ["email"], incremental_window=("updated_at", ">", "2025-01-02 00:00:00")
        )
        assert conn.execute(sql, params).fetchone() is not None

    def test_row_filters_apply_on_both_sides_of_the_windowed_probe(self):
        # Extraction only reads `pro` rows, so a `free` row with the same key is not a duplicate it
        # would have to merge.
        conn = self._conn([(1, "a@x.com", "2025-01-01 00:00:00", "free"), (2, "a@x.com", "2025-01-03 00:00:00", "pro")])
        plan_filter = ValidatedRowFilter(column="plan", operator="=", value="pro", category=ColumnTypeCategory.STRING)
        sql, params = _duplicate_primary_keys_query(
            "analytics",
            "users",
            ["email"],
            incremental_window=("updated_at", ">", "2025-01-02 00:00:00"),
            row_filters=[plan_filter],
        )
        assert conn.execute(sql, params).fetchone() is None

        sql, params = _duplicate_primary_keys_query("analytics", "users", ["email"], row_filters=[plan_filter])
        assert conn.execute(sql, params).fetchone() is None

    def test_a_row_filter_on_the_merge_key_still_finds_duplicates(self):
        # The windowed probe joins the table to a subquery that exposes the merge key too, so a
        # filter on that key has to name the alias or DuckDB cannot tell the two apart. The binder
        # error used to be caught as "the key repeats", which rejected a table whose key is unique.
        conn = self._conn(
            [
                (1, "a@x.com", "2025-01-03 00:00:00", "pro"),
                (1, "b@x.com", "2025-01-03 00:00:00", "pro"),
                (2, "c@x.com", "2025-01-03 00:00:00", "pro"),
            ]
        )
        id_filter = ValidatedRowFilter(column="id", operator="IN", value=[1, 2], category=ColumnTypeCategory.INTEGER)
        sql, params = _duplicate_primary_keys_query(
            "analytics",
            "users",
            ["id"],
            incremental_window=("updated_at", ">", "2025-01-02 00:00:00"),
            row_filters=[id_filter],
        )
        assert conn.execute(sql, params).fetchone() is not None
