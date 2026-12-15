import os
import re
import tempfile
import itertools
from collections.abc import Callable, Collection, Iterator
from contextlib import contextmanager
from datetime import UTC, date, datetime, timedelta
from fnmatch import fnmatch
from types import SimpleNamespace
from typing import Any, cast
from uuid import uuid4

import pytest
import time_machine
from unittest.mock import MagicMock, call, patch

import duckdb
import psycopg
from clickhouse_driver import Client
from clickhouse_driver.errors import Error as ClickHouseError
from dagster import SensorResult
from parameterized import parameterized

from posthog.clickhouse.client.connection import get_client_from_pool
from posthog.dags.common import JobOwners
from posthog.dags.events_backfill_to_duckling import (
    _DUCKLAKE_FILE_PARTITION_VALUE_FIXUP_ENV_VAR,
    BACKEND_UNKNOWN_REASON,
    DUCKLAKE_ALIAS,
    DUCKLING_BACKFILL_CONCURRENCY_TAG,
    EVENTS_COLUMNS,
    EVENTS_COLUMNS_V2,
    EVENTS_CONCURRENCY_TAG,
    EVENTS_SOURCE_INSERTED_AT_MARKER_COLUMN,
    EVENTS_SOURCE_INSERTED_AT_PROVENANCE_GUARD_ERROR,
    EVENTS_SOURCE_INSERTED_AT_REQUIRED_COLUMNS,
    EVENTS_TABLE_COMMON_COLUMNS,
    EVENTS_TABLE_DDL,
    EVENTS_TABLE_DDL_V2,
    EVENTS_TRINO_COLUMN_TYPES,
    EVENTS_TRINO_COLUMN_TYPES_V2,
    EVENTS_TRINO_COLUMNS,
    EVENTS_TRINO_COLUMNS_V2,
    EXPECTED_DUCKLAKE_EVENTS_COLUMNS,
    EXPECTED_DUCKLAKE_EVENTS_COLUMNS_V2,
    EXPECTED_DUCKLAKE_PERSONS_COLUMNS,
    HOGLAKE_ADD_FILES_MAX_FILES,
    HOGLAKE_FLAG_DEFERRED_REASON,
    HOGLAKE_FULL_EXPORT_MAX_WRITERS,
    HOGLAKE_FULL_EXPORT_SLACK_DAYS,
    HOGLAKE_NOT_ENABLED_REASON,
    MAX_S3_FILE_FANOUT,
    PERSONS_COLUMNS,
    PERSONS_CONCURRENCY_TAG,
    PERSONS_TABLE_DDL,
    PERSONS_TRINO_COLUMN_TYPES,
    PERSONS_TRINO_COLUMNS,
    TARGET_ROWS_PER_FILE,
    DucklingBackfillConfig,
    DucklingTarget,
    HoglakeBackfillNotEnabled,
    HoglakeDay,
    _compute_fanout,
    _connect_duckgres,
    _connection_dropped,
    _duckgres_backfill_options,
    _duckgres_events_columns,
    _DuckgresSession,
    _ducklake_file_partition_value_fixup_enabled,
    _estimate_export_row_count,
    _events_source_part_proof_sql,
    _events_source_part_proof_summary_sql,
    _execute_export_with_retry,
    _fixup_partition_values_for_added_files,
    _get_cluster,
    _glob_run_files,
    _is_transient_s3_error,
    _resolve_duckling_target,
    _resolve_table_names,
    _run_duckling_events_backfill,
    _run_duckling_persons_backfill,
    _set_table_partitioning,
    _stale_run_outcome,
    _validate_events_source_inserted_at_provenance,
    _validate_identifier,
    delete_events_partition_data,
    duckling_events_backfill_job,
    duckling_events_daily_backfill_sensor,
    duckling_events_full_backfill_sensor,
    duckling_persons_backfill_job,
    duckling_persons_daily_backfill_sensor,
    duckling_persons_full_backfill_sensor,
    export_events_to_duckling_s3,
    export_persons_full_to_duckling_s3,
    export_persons_to_duckling_s3,
    get_s3_url_for_clickhouse,
    hoglake_days_with_rows,
    is_full_export_partition,
    parse_partition_key,
    parse_partition_key_dates,
    plan_hoglake_full_export,
    register_files_with_duckling,
    register_persons_files_with_duckling,
    schedulable_backfill_team_memberships,
    table_exists,
)

from products.data_warehouse.backend.facade.backfill_status import BackfillOutcome, get_months_in_range
from products.managed_warehouse.backend.facade.api import EARLIEST_BACKFILL_DATE
from products.managed_warehouse.backend.facade.client import ServiceCredential, ServiceCredentialUnavailable
from products.managed_warehouse.backend.facade.contracts import (
    ControlPlaneStorage,
    CPUnavailableError,
    DuckgresConnectionRefused,
    DuckgresOrganizationUnavailable,
    DuckLakeDayReplacement,
    DuckLakeTableLayoutError,
    DuckLakeTableReplacement,
    DucklingTables,
    ManagedWarehouseTableNames,
    ManagedWarehouseTeamMembership,
    ServiceCredentialConnect,
)

_DUCKGRES_REFUSAL = "this server requires connecting via <org-id>.dw.us.postwh.com"


@pytest.fixture(autouse=True)
def _disable_ducklake_file_partition_value_fixup_by_default():
    # The ducklake_file_partition_value fix-up is gated by DUCKLAKE_FILE_PARTITION_VALUE_FIXUP_ENABLED, which defaults on
    # in production. Most tests in this file use mock connections that can't
    # actually run the fix-up; default to off here and let the ducklake_file_partition_value-specific
    # tests override with their own @patch(..., return_value=True).
    with patch(
        "posthog.dags.events_backfill_to_duckling._ducklake_file_partition_value_fixup_enabled", return_value=False
    ):
        yield


class TestDucklingBackfillAlertRouting:
    @parameterized.expand(
        [
            ("events", duckling_events_backfill_job),
            ("persons", duckling_persons_backfill_job),
        ]
    )
    def test_backfill_jobs_alert_managed_warehouse(self, _name, job):
        assert job.tags["owner"] == JobOwners.TEAM_MANAGED_WAREHOUSE.value
        assert "disable_slack_notifications" not in job.tags


@pytest.fixture(autouse=True)
def _default_to_a_ducklake_warehouse_without_a_prefix():
    # Without a control plane, a lookup would reach for the network. Tests of hoglake or a prefix override these.
    with (
        patch("posthog.dags.events_backfill_to_duckling.get_trino_backend", return_value="ducklake"),
        patch("posthog.dags.events_backfill_to_duckling.get_control_plane_data_path", return_value=None),
    ):
        yield


class TestResolveDucklingTarget:
    @patch("posthog.dags.events_backfill_to_duckling._resolve_table_names", return_value=("events", "persons"))
    @patch("posthog.dags.events_backfill_to_duckling.get_stored_bucket_config", return_value=None)
    @patch("posthog.dags.events_backfill_to_duckling.get_org_id_for_team", return_value="org-1")
    def test_resolves_bucket_from_control_plane(
        self, mock_org: MagicMock, _mock_server: MagicMock, _mock_tables: MagicMock
    ):
        # The control plane is the authoritative owner of the bucket name.
        with patch(
            "posthog.dags.events_backfill_to_duckling.get_control_plane_storage",
            return_value=ControlPlaneStorage(
                bucket="posthog-duckling-org-1-mw-prod-us", data_path="s3://posthog-duckling-org-1-mw-prod-us/"
            ),
        ) as mock_cp:
            target = _resolve_duckling_target(7)

        assert target == DucklingTarget(
            team_id=7,
            organization_id="org-1",
            bucket="posthog-duckling-org-1-mw-prod-us",
            bucket_region="us-east-1",
        )
        mock_org.assert_called_once_with(7)
        mock_cp.assert_called_once_with("org-1")

    @patch("posthog.dags.events_backfill_to_duckling._resolve_table_names", return_value=("events", "persons"))
    @patch("posthog.dags.events_backfill_to_duckling.get_org_id_for_team", return_value="org-1")
    def test_control_plane_wins_over_stale_stored_server_bucket(self, _mock_org: MagicMock, _mock_tables: MagicMock):
        # A row provisioned before the naming fix carries a stale bucket; the CP value
        # must win so the backfill never exports to a bucket that doesn't exist.
        server = MagicMock(bucket="posthog-duckling-stale-prod-us", region="us-east-1")
        with (
            patch(
                "posthog.dags.events_backfill_to_duckling.get_stored_bucket_config",
                return_value=server,
            ),
            patch(
                "posthog.dags.events_backfill_to_duckling.get_control_plane_storage",
                return_value=ControlPlaneStorage(
                    bucket="posthog-duckling-org-1-mw-prod-us", data_path="s3://posthog-duckling-org-1-mw-prod-us/"
                ),
            ),
        ):
            target = _resolve_duckling_target(7)

        assert target.bucket == "posthog-duckling-org-1-mw-prod-us"

    @parameterized.expand(
        [
            ("per_org_ducklake_bucket", "posthog-duckling-org-1-mw-prod-us", True),
            # A shared bucket holds the warehouse under a prefix that only the control plane names, so exporting to
            # its root would put the files outside the warehouse.
            ("shared_bucket", "shared-warehouses", False),
            ("no_stored_server", None, False),
        ]
    )
    @patch("posthog.dags.events_backfill_to_duckling._resolve_table_names", return_value=("events", "persons"))
    @patch("posthog.dags.events_backfill_to_duckling.get_org_id_for_team", return_value="org-1")
    def test_falls_back_to_a_stored_per_org_bucket_when_the_control_plane_cannot_answer(
        self, _name, stored_bucket: str | None, falls_back: bool, _mock_org: MagicMock, _mock_tables: MagicMock
    ):
        server = MagicMock(bucket=stored_bucket, region="us-east-1") if stored_bucket else None
        with (
            patch("posthog.dags.events_backfill_to_duckling.get_stored_bucket_config", return_value=server),
            patch("posthog.dags.events_backfill_to_duckling.get_control_plane_storage", return_value=None),
        ):
            if falls_back:
                assert _resolve_duckling_target(7).bucket == stored_bucket
            else:
                with pytest.raises(ValueError, match="No S3 bucket resolvable"):
                    _resolve_duckling_target(7)

    @patch("posthog.dags.events_backfill_to_duckling.get_org_id_for_team", return_value="org-1")
    def test_resolves_a_hoglake_target_from_the_data_path_without_the_ducklake_table_names(self, _mock_org: MagicMock):
        with (
            patch("posthog.dags.events_backfill_to_duckling.get_trino_backend", return_value="hoglake"),
            patch(
                "posthog.dags.events_backfill_to_duckling.get_control_plane_data_path",
                return_value="s3://shared-warehouses/warehouses/org-1/",
            ),
            patch("posthog.dags.events_backfill_to_duckling._resolve_table_names") as mock_tables,
            patch("posthog.dags.events_backfill_to_duckling.get_control_plane_storage") as mock_bucket,
        ):
            target = _resolve_duckling_target(7)

        assert target == DucklingTarget(
            team_id=7,
            organization_id="org-1",
            bucket="shared-warehouses",
            bucket_region="us-east-1",
            backend="hoglake",
            data_path="s3://shared-warehouses/warehouses/org-1/",
        )
        mock_tables.assert_not_called()
        mock_bucket.assert_not_called()

    @patch("posthog.dags.events_backfill_to_duckling.get_org_id_for_team", return_value="org-1")
    def test_a_hoglake_target_needs_the_control_plane_data_path(self, _mock_org: MagicMock):
        with patch("posthog.dags.events_backfill_to_duckling.get_trino_backend", return_value="hoglake"):
            with pytest.raises(ValueError, match="No S3 data path resolvable"):
                _resolve_duckling_target(7)

    @patch("posthog.dags.events_backfill_to_duckling._resolve_table_names", return_value=("events", "persons"))
    @patch("posthog.dags.events_backfill_to_duckling.get_org_id_for_team", return_value="org-1")
    def test_refuses_a_ducklake_warehouse_that_keeps_its_data_under_a_prefix(
        self, _mock_org: MagicMock, _mock_tables: MagicMock
    ):
        with patch(
            "posthog.dags.events_backfill_to_duckling.get_control_plane_storage",
            return_value=ControlPlaneStorage(
                bucket="shared-warehouses", data_path="s3://shared-warehouses/warehouses/org-1/"
            ),
        ):
            with pytest.raises(ValueError, match="cannot export to a prefix"):
                _resolve_duckling_target(7)

    @parameterized.expand(
        [
            ("stored_duckling_bucket_keeps_running_as_ducklake", "posthog-duckling-org-1-mw-prod-us", True),
            ("stored_shared_customer_bucket_cannot_tell_the_backend", "shared-warehouses", False),
            ("no_stored_server_cannot_tell_the_backend", None, False),
        ]
    )
    @patch("posthog.dags.events_backfill_to_duckling._resolve_table_names", return_value=("events", "persons"))
    @patch("posthog.dags.events_backfill_to_duckling.get_org_id_for_team", return_value="org-1")
    def test_a_trino_status_outage_only_spares_warehouses_with_a_ducklake_bucket(
        self, _name, stored_bucket: str | None, spared: bool, _mock_org: MagicMock, _mock_tables: MagicMock
    ):
        server = MagicMock(bucket=stored_bucket, region="us-east-1") if stored_bucket else None
        with (
            patch(
                "posthog.dags.events_backfill_to_duckling.get_trino_backend",
                side_effect=CPUnavailableError("control plane down"),
            ),
            patch("posthog.dags.events_backfill_to_duckling.get_stored_bucket_config", return_value=server),
            patch("posthog.dags.events_backfill_to_duckling.get_control_plane_storage", return_value=None),
        ):
            if spared:
                assert _resolve_duckling_target(7).bucket == stored_bucket
            else:
                with pytest.raises(CPUnavailableError):
                    _resolve_duckling_target(7)


class TestResolveTableNames:
    """The DAG-side wrapper passes the accessor's names through fail-closed validation."""

    def test_passes_through_resolved_names(self):
        with patch(
            "posthog.dags.events_backfill_to_duckling.resolve_events_persons_tables",
            return_value=DucklingTables(events_table="events_alpha", persons_table="persons_alpha"),
        ):
            assert _resolve_table_names(1) == ("events_alpha", "persons_alpha")

    def test_unsafe_resolved_name_is_rejected(self):
        with patch(
            "posthog.dags.events_backfill_to_duckling.resolve_events_persons_tables",
            return_value=DucklingTables(events_table="events_a-b; DROP", persons_table="persons"),
        ):
            with pytest.raises(ValueError):
                _resolve_table_names(1)


class TestParsePartitionKey:
    @parameterized.expand(
        [
            ("12345_2024-01-15", (12345, "2024-01-15")),
            ("1_2020-12-31", (1, "2020-12-31")),
            ("999999_2025-06-01", (999999, "2025-06-01")),
            ("12345_2024-01", (12345, "2024-01")),
            ("1_2020-12", (1, "2020-12")),
        ]
    )
    def test_valid_partition_keys(self, input_key, expected):
        assert parse_partition_key(input_key) == expected

    @parameterized.expand(
        [
            ("invalid", "Invalid partition key format"),
            ("abc_2024-01-15", "Invalid team_id"),
            ("12345_invalid-date", "Invalid date"),
            ("12345_2024/01/15", "Invalid date"),
            ("12345", "Invalid partition key format"),
            ("", "Invalid partition key format"),
        ]
    )
    def test_invalid_partition_keys(self, input_key, expected_error_substr):
        with pytest.raises(ValueError) as exc_info:
            parse_partition_key(input_key)
        assert expected_error_substr in str(exc_info.value)


class TestGetS3UrlForClickhouse:
    @parameterized.expand(
        [
            (
                "bucket",
                "us-east-1",
                "path/file.parquet",
                "https://bucket.s3.us-east-1.amazonaws.com/path/file.parquet",
            ),
            (
                "my-bucket",
                "eu-west-1",
                "a/b/c.parquet",
                "https://my-bucket.s3.eu-west-1.amazonaws.com/a/b/c.parquet",
            ),
            (
                "duckling-bucket",
                "us-west-2",
                "backfill/events/123/2024/01/15/abc.parquet",
                "https://duckling-bucket.s3.us-west-2.amazonaws.com/backfill/events/123/2024/01/15/abc.parquet",
            ),
        ]
    )
    def test_url_format(self, bucket, region, path, expected):
        assert get_s3_url_for_clickhouse(bucket, region, path) == expected


class TestValidateIdentifier:
    @parameterized.expand(
        [
            ("valid",),
            ("valid_with_underscore",),
            ("Valid123",),
            ("_leading_underscore",),
            ("main",),
            ("duckling",),
        ]
    )
    def test_valid_identifiers(self, identifier):
        # Should not raise
        _validate_identifier(identifier)

    @parameterized.expand(
        [
            ("invalid-hyphen", "Invalid SQL identifier"),
            ("invalid.dot", "Invalid SQL identifier"),
            ("invalid;semicolon", "Invalid SQL identifier"),
            ("invalid'quote", "Invalid SQL identifier"),
            ('invalid"doublequote', "Invalid SQL identifier"),
            ("invalid space", "Invalid SQL identifier"),
            ("DROP TABLE users;--", "Invalid SQL identifier"),
        ]
    )
    def test_invalid_identifiers(self, identifier, expected_error_substr):
        with pytest.raises(ValueError) as exc_info:
            _validate_identifier(identifier)
        assert expected_error_substr in str(exc_info.value)


class TestTableExists:
    """Identifier-validation tests for `table_exists`.

    The actual existence check now runs against a duckgres pgwire server, so
    the round-trip behavior is covered by integration tests rather than this
    unit suite. The validation here still runs before any SQL executes,
    so a `MagicMock()` connection is sufficient.
    """

    def test_rejects_invalid_catalog_alias(self):
        with pytest.raises(ValueError) as exc_info:
            table_exists(MagicMock(), "invalid;injection", "main", "test")
        assert "Invalid SQL identifier" in str(exc_info.value)

    def test_rejects_invalid_schema(self):
        with pytest.raises(ValueError) as exc_info:
            table_exists(MagicMock(), "memory", "DROP TABLE", "test")
        assert "Invalid SQL identifier" in str(exc_info.value)

    def test_rejects_invalid_table(self):
        with pytest.raises(ValueError) as exc_info:
            table_exists(MagicMock(), "memory", "main", "test'; DROP TABLE users;--")
        assert "Invalid SQL identifier" in str(exc_info.value)


class TestDuckgresEventsColumns:
    TARGET = DucklingTarget(team_id=2, organization_id="org-1", bucket="bkt", bucket_region="us-east-1")

    def test_reads_columns_with_a_single_describe(self):
        result = MagicMock()
        result.fetchall.return_value = [("uuid", "UUID", "NO"), ("inserted_at", "TIMESTAMPTZ", "YES")]
        conn = MagicMock()
        conn.execute.return_value = result

        assert _duckgres_events_columns(conn, self.TARGET) == {
            "uuid": ("UUID", False),
            "inserted_at": ("TIMESTAMPTZ", True),
        }
        assert conn.execute.call_count == 1

    def test_normalizes_mixed_case_column_names(self):
        result = MagicMock()
        result.fetchall.return_value = [
            ("INSERTED_AT", "TIMESTAMPTZ", "YES"),
            ("_SOURCE_INSERTED_AT_VERSION", "SMALLINT", "YES"),
        ]
        conn = MagicMock()
        conn.execute.return_value = result

        assert _duckgres_events_columns(conn, self.TARGET) == {
            "inserted_at": ("TIMESTAMPTZ", True),
            "_source_inserted_at_version": ("SMALLINT", True),
        }

    def test_rejects_invalid_table_identifier_before_describe(self):
        conn = MagicMock()
        target = DucklingTarget(
            team_id=2,
            organization_id="org-1",
            bucket="bkt",
            bucket_region="us-east-1",
            events_table="events; DROP TABLE users",
        )

        with pytest.raises(ValueError, match="Invalid SQL identifier"):
            _duckgres_events_columns(conn, target)
        conn.execute.assert_not_called()

    def test_missing_table_returns_none(self):
        conn = MagicMock()
        conn.execute.side_effect = psycopg.errors.UndefinedTable("missing")

        assert _duckgres_events_columns(conn, self.TARGET) is None

    @parameterized.expand([("empty", []), ("malformed", [("uuid",)])])
    def test_unreadable_existing_table_fails_closed(self, _name, rows):
        result = MagicMock()
        result.fetchall.return_value = rows
        conn = MagicMock()
        conn.execute.return_value = result

        with pytest.raises(DuckLakeTableLayoutError, match="Could not read schema metadata"):
            _duckgres_events_columns(conn, self.TARGET)

    def test_metadata_query_error_propagates(self):
        conn = MagicMock()
        conn.execute.side_effect = RuntimeError("metadata unavailable")

        with pytest.raises(RuntimeError, match="metadata unavailable"):
            _duckgres_events_columns(conn, self.TARGET)


class TestEventsDDL:
    def test_events_ddl_is_valid_sql(self):
        conn = duckdb.connect()
        conn.execute("CREATE SCHEMA IF NOT EXISTS memory.posthog")
        ddl = EVENTS_TABLE_DDL.format(catalog="memory", table="events")
        conn.execute(ddl)

        # Verify table was created with expected columns
        result = conn.execute("DESCRIBE memory.posthog.events").fetchall()
        column_names = {row[0] for row in result}

        assert column_names == EXPECTED_DUCKLAKE_EVENTS_COLUMNS
        conn.close()

    def test_events_ddl_is_idempotent(self):
        conn = duckdb.connect()
        conn.execute("CREATE SCHEMA IF NOT EXISTS memory.posthog")
        ddl = EVENTS_TABLE_DDL.format(catalog="memory", table="events")
        # Should not raise on second execution
        conn.execute(ddl)
        conn.execute(ddl)
        conn.close()

    def test_events_ddl_honors_suffixed_table_name(self):
        conn = duckdb.connect()
        conn.execute("CREATE SCHEMA IF NOT EXISTS memory.posthog")
        conn.execute(EVENTS_TABLE_DDL.format(catalog="memory", table="events_alpha"))

        result = conn.execute("DESCRIBE memory.posthog.events_alpha").fetchall()
        assert {row[0] for row in result} == EXPECTED_DUCKLAKE_EVENTS_COLUMNS
        conn.close()

    def test_events_ddl_v2_adds_nullable_source_timestamp_and_marker(self):
        conn = duckdb.connect()
        conn.execute("CREATE SCHEMA IF NOT EXISTS memory.posthog")
        conn.execute(EVENTS_TABLE_DDL_V2.format(catalog="memory", table="events"))

        columns = {row[0]: row for row in conn.execute("DESCRIBE memory.posthog.events").fetchall()}

        assert set(columns) == EXPECTED_DUCKLAKE_EVENTS_COLUMNS_V2
        assert columns["inserted_at"][1:3] == ("TIMESTAMP WITH TIME ZONE", "YES")
        assert columns["_source_inserted_at_version"][1:3] == ("SMALLINT", "YES")
        assert columns["_inserted_at"][1] == "TIMESTAMP WITH TIME ZONE"
        conn.close()


class TestPersonsDDL:
    def test_persons_ddl_is_valid_sql(self):
        conn = duckdb.connect()
        conn.execute("CREATE SCHEMA IF NOT EXISTS memory.posthog")
        ddl = PERSONS_TABLE_DDL.format(catalog="memory", table="persons")
        conn.execute(ddl)

        # Verify table was created with expected columns
        result = conn.execute("DESCRIBE memory.posthog.persons").fetchall()
        column_names = {row[0] for row in result}

        assert column_names == EXPECTED_DUCKLAKE_PERSONS_COLUMNS
        conn.close()

    def test_persons_ddl_is_idempotent(self):
        conn = duckdb.connect()
        conn.execute("CREATE SCHEMA IF NOT EXISTS memory.posthog")
        ddl = PERSONS_TABLE_DDL.format(catalog="memory", table="persons")
        # Should not raise on second execution
        conn.execute(ddl)
        conn.execute(ddl)
        conn.close()

    def test_persons_ddl_honors_suffixed_table_name(self):
        conn = duckdb.connect()
        conn.execute("CREATE SCHEMA IF NOT EXISTS memory.posthog")
        conn.execute(PERSONS_TABLE_DDL.format(catalog="memory", table="persons_beta"))

        result = conn.execute("DESCRIBE memory.posthog.persons_beta").fetchall()
        assert {row[0] for row in result} == EXPECTED_DUCKLAKE_PERSONS_COLUMNS
        conn.close()


class TestParsePartitionKeyDates:
    @patch("posthog.dags.events_backfill_to_duckling.timezone")
    def test_daily_format_returns_single_date(self, mock_timezone):
        mock_timezone.now.return_value = datetime(2024, 6, 15, 12, 0, 0)
        team_id, dates = parse_partition_key_dates("12345_2024-01-15")
        assert team_id == 12345
        assert dates == [datetime(2024, 1, 15)]

    @patch("posthog.dags.events_backfill_to_duckling.timezone")
    def test_daily_format_future_date_returns_empty(self, mock_timezone):
        mock_timezone.now.return_value = datetime(2024, 6, 15, 12, 0, 0)
        team_id, dates = parse_partition_key_dates("12345_2024-06-20")
        assert team_id == 12345
        assert dates == []

    @patch("posthog.dags.events_backfill_to_duckling.timezone")
    def test_monthly_format_past_month_returns_all_days(self, mock_timezone):
        mock_timezone.now.return_value = datetime(2024, 6, 15, 12, 0, 0)
        team_id, dates = parse_partition_key_dates("12345_2024-01")
        assert team_id == 12345
        assert len(dates) == 31
        assert dates[0] == datetime(2024, 1, 1)
        assert dates[-1] == datetime(2024, 1, 31)

    @patch("posthog.dags.events_backfill_to_duckling.timezone")
    def test_monthly_format_current_month_returns_up_to_yesterday(self, mock_timezone):
        mock_timezone.now.return_value = datetime(2024, 6, 15, 12, 0, 0)
        team_id, dates = parse_partition_key_dates("12345_2024-06")
        assert team_id == 12345
        assert len(dates) == 14
        assert dates[0] == datetime(2024, 6, 1)
        assert dates[-1] == datetime(2024, 6, 14)

    @patch("posthog.dags.events_backfill_to_duckling.timezone")
    def test_monthly_format_future_month_returns_empty(self, mock_timezone):
        mock_timezone.now.return_value = datetime(2024, 6, 15, 12, 0, 0)
        team_id, dates = parse_partition_key_dates("12345_2024-07")
        assert team_id == 12345
        assert dates == []

    @patch("posthog.dags.events_backfill_to_duckling.timezone")
    def test_monthly_format_leap_year_february(self, mock_timezone):
        mock_timezone.now.return_value = datetime(2024, 6, 15, 12, 0, 0)
        team_id, dates = parse_partition_key_dates("12345_2024-02")
        assert team_id == 12345
        assert len(dates) == 29
        assert dates[-1] == datetime(2024, 2, 29)

    @patch("posthog.dags.events_backfill_to_duckling.timezone")
    def test_monthly_format_non_leap_year_february(self, mock_timezone):
        mock_timezone.now.return_value = datetime(2024, 6, 15, 12, 0, 0)
        team_id, dates = parse_partition_key_dates("12345_2023-02")
        assert team_id == 12345
        assert len(dates) == 28
        assert dates[-1] == datetime(2023, 2, 28)


class TestGetMonthsInRange:
    @parameterized.expand(
        [
            (date(2024, 1, 15), date(2024, 1, 20), ["2024-01"]),
            (date(2024, 1, 1), date(2024, 3, 15), ["2024-01", "2024-02", "2024-03"]),
            (
                date(2023, 11, 1),
                date(2024, 2, 15),
                ["2023-11", "2023-12", "2024-01", "2024-02"],
            ),
            (
                date(2022, 6, 1),
                date(2024, 2, 15),
                [
                    "2022-06",
                    "2022-07",
                    "2022-08",
                    "2022-09",
                    "2022-10",
                    "2022-11",
                    "2022-12",
                    "2023-01",
                    "2023-02",
                    "2023-03",
                    "2023-04",
                    "2023-05",
                    "2023-06",
                    "2023-07",
                    "2023-08",
                    "2023-09",
                    "2023-10",
                    "2023-11",
                    "2023-12",
                    "2024-01",
                    "2024-02",
                ],
            ),
        ]
    )
    def test_returns_correct_months(self, start_date, end_date, expected):
        assert get_months_in_range(start_date, end_date) == expected


class TestSetTablePartitioning:
    """Identifier-validation only — the SET PARTITIONED BY behavior itself is a
    DuckLake property and is exercised via duckgres integration tests rather
    than this unit suite.
    """

    def test_partitioning_rejects_invalid_identifiers(self):
        mock_context = MagicMock()

        with pytest.raises(ValueError) as exc_info:
            _set_table_partitioning(
                MagicMock(),
                "test; DROP TABLE",
                "events",
                "year(timestamp)",
                mock_context,
                team_id=123,
            )
        assert "Invalid SQL identifier" in str(exc_info.value)

        with pytest.raises(ValueError) as exc_info:
            _set_table_partitioning(
                MagicMock(),
                "test_catalog",
                "events'; --",
                "year(timestamp)",
                mock_context,
                team_id=123,
            )
        assert "Invalid SQL identifier" in str(exc_info.value)


class TestExportSQLOrderBy:
    def test_events_columns_can_be_used_in_order_by(self):
        """Verify that the columns used in ORDER BY exist in EVENTS_COLUMNS."""
        # The ORDER BY clause uses: event, distinct_id, timestamp
        # These should all be present in EVENTS_COLUMNS
        events_columns_lower = EVENTS_COLUMNS.lower()
        assert "event" in events_columns_lower
        assert "distinct_id" in events_columns_lower
        assert "timestamp" in events_columns_lower

    def test_persons_columns_can_be_used_in_order_by(self):
        """Verify that the columns used in ORDER BY exist in PERSONS_COLUMNS."""
        # The ORDER BY clause uses: distinct_id, _timestamp
        # These should all be present in PERSONS_COLUMNS
        persons_columns_lower = PERSONS_COLUMNS.lower()
        assert "distinct_id" in persons_columns_lower
        assert "_timestamp" in persons_columns_lower


class TestIsFullExportPartition:
    @parameterized.expand(
        [
            ("12345", True),
            ("1", True),
            ("999999", True),
            ("12345_2024-01-15", False),
            ("12345_2024-01", False),
            ("1_2020-12-31", False),
            (
                "12345-2024-01",
                False,
            ),  # Invalid format with hyphen instead of underscore
            ("abc", False),  # Non-numeric
            ("", False),  # Empty string
        ]
    )
    def test_detects_partition_format(self, key, expected):
        assert is_full_export_partition(key) == expected


class TestDeleteErrorHandling:
    """Verify the exception contract for delete_*_partition_data.

    Missing-table errors must be swallowed (return 0) so first-run partitions
    don't fail. Operational/connection errors must propagate so caller-level
    retry/handling can deal with transient failures.
    """

    @parameterized.expand(
        [
            ("events", "delete_events_partition_data", datetime(2024, 1, 1)),
            ("persons_daily", "delete_persons_partition_data", datetime(2024, 1, 1)),
            ("persons_full", "delete_persons_partition_data", None),
        ]
    )
    @patch("posthog.dags.events_backfill_to_duckling.logger")
    def test_handles_missing_table(self, _label, fn_name, partition_date, mock_logger):
        from posthog.dags import events_backfill_to_duckling as mod

        delete_fn = getattr(mod, fn_name)
        mock_conn = MagicMock()
        mock_conn.cursor.return_value.__enter__.return_value.execute.side_effect = psycopg.errors.UndefinedTable()

        count = delete_fn(MagicMock(), MagicMock(), 12345, partition_date, conn=mock_conn)

        assert count == 0
        assert mock_logger.exception.call_count == 0

    @parameterized.expand(
        [
            ("events", "delete_events_partition_data"),
            ("persons", "delete_persons_partition_data"),
        ]
    )
    def test_bubbles_operational_error(self, _label, fn_name):
        from posthog.dags import events_backfill_to_duckling as mod

        delete_fn = getattr(mod, fn_name)
        mock_conn = MagicMock()
        mock_conn.cursor.return_value.__enter__.return_value.execute.side_effect = psycopg.OperationalError("timeout")

        with pytest.raises(psycopg.OperationalError):
            delete_fn(MagicMock(), MagicMock(), 12345, datetime(2024, 1, 1), conn=mock_conn)


class TestDeleteRangePredicate:
    """Validate the half-open range predicate used by delete_*_partition_data.

    These tests use in-process DuckDB ($N parameter binding) to verify the SQL
    logic independently of the psycopg→duckgres connection path. The production
    code uses psycopg %s bindings; the date-range predicate itself is binding-
    agnostic and should behave identically through either binding layer.
    """

    @parameterized.expand(
        [
            # (timestamps_to_insert, target_date, expected_deleted, expected_remaining)
            (
                [
                    "2024-01-15 00:00:00",
                    "2024-01-15 12:30:00",
                    "2024-01-15 23:59:59.999999",
                ],
                "2024-01-15",
                3,
                0,
            ),
            (
                [
                    "2024-01-14 23:59:59.999999",
                    "2024-01-15 00:00:00",
                    "2024-01-16 00:00:00",
                ],
                "2024-01-15",
                1,
                2,
            ),
            (
                [
                    "2024-02-29 00:00:00",
                    "2024-02-29 23:59:59.999999",
                    "2024-03-01 00:00:00",
                ],
                "2024-02-29",
                2,
                1,
            ),
        ]
    )
    def test_range_predicate_deletes_correct_rows(self, timestamps, target_date, expected_deleted, expected_remaining):
        conn = duckdb.connect()
        try:
            conn.execute("CREATE TABLE events (team_id INTEGER, timestamp TIMESTAMPTZ)")
            for ts in timestamps:
                conn.execute("INSERT INTO events VALUES (1, ?)", [ts])

            date_str = target_date
            next_date_str = (datetime.strptime(target_date, "%Y-%m-%d") + timedelta(days=1)).strftime("%Y-%m-%d")

            result = conn.execute(
                "DELETE FROM events WHERE team_id = $1 AND timestamp >= $2 AND timestamp < $3",
                [1, date_str, next_date_str],
            ).fetchone()

            deleted = result[0] if result else 0
            assert deleted == expected_deleted

            row = conn.execute("SELECT count(*) FROM events").fetchone()
            remaining = row[0] if row else 0
            assert remaining == expected_remaining
        finally:
            conn.close()


class TestFullBackfillSensorEarliestDate:
    @parameterized.expand(
        [
            # (earliest_dt_from_clickhouse, expected_first_month)
            ("pre-2015 clamped to 2015-01", date(2015, 1, 1), "2015-01"),
            ("exactly 2015-01-01 unchanged", date(2015, 1, 1), "2015-01"),
            ("post-2015 unchanged", date(2020, 6, 15), "2020-06"),
        ]
    )
    @patch("posthog.dags.events_backfill_to_duckling.resolve_team_earliest_event_date")
    @patch("posthog.dags.events_backfill_to_duckling.list_enabled_backfill_team_memberships")
    @patch("posthog.dags.events_backfill_to_duckling.timezone")
    @patch("posthog.dags.events_backfill_to_duckling.stale_running_partitions", new=MagicMock(return_value=[]))
    def test_earliest_date_clamped(
        self,
        _name,
        earliest_dt,
        expected_first_month,
        mock_tz,
        mock_list_rows,
        mock_get_earliest,
    ):
        from dagster import DagsterInstance, SensorResult, build_sensor_context

        mock_tz.now.return_value = datetime(2025, 2, 10, 12, 0, 0)
        mock_get_earliest.return_value = earliest_dt

        backfill = self._bf(1)  # unresolved → sensor resolves + caches it
        mock_list_rows.return_value = [backfill]

        instance = DagsterInstance.ephemeral()
        context = build_sensor_context(instance=instance)
        result = duckling_events_full_backfill_sensor(context)
        assert isinstance(result, SensorResult)
        assert result.run_requests is not None

        assert len(result.run_requests) > 0
        first_key = result.run_requests[0].partition_key
        assert first_key == f"1_{expected_first_month}"
        # Round-robin order is oldest-month-first for a single team.
        assert result.run_requests[0].run_key == first_key
        # The same tick uses the freshly resolved date (the contract is frozen, so the
        # sensor replaces its local value rather than mutating the control-plane row).

    def test_earliest_backfill_date_is_2015(self):
        assert EARLIEST_BACKFILL_DATE == datetime(2015, 1, 1)

    @staticmethod
    def _bf(team_id: int, earliest: date | None = None) -> ManagedWarehouseTeamMembership:
        schema_name = f"schema_{team_id}"
        return ManagedWarehouseTeamMembership(
            team_id=team_id,
            organization_id="org-a",
            schema_name=schema_name,
            enabled=True,
            backfill_enabled=True,
            table_names=ManagedWarehouseTableNames(
                events_table=f"events_{schema_name}",
                persons_table=f"persons_{schema_name}",
                data_imports_schema=f"posthog_data_imports_{schema_name}",
            ),
            earliest_event_date=earliest,
        )

    def _run_full_sensor(self, backfills, *, now, get_earliest, existing=None, get_runs=None):
        """Drive duckling_events_full_backfill_sensor against mocked backfills + an ephemeral instance."""
        from dagster import DagsterInstance, build_sensor_context

        with (
            patch("posthog.dags.events_backfill_to_duckling.timezone") as mock_tz,
            patch("posthog.dags.events_backfill_to_duckling.list_enabled_backfill_team_memberships") as mock_list_rows,
            patch("posthog.dags.events_backfill_to_duckling.ManagedWarehouseBackfillPartition") as mock_projection,
            patch("posthog.dags.events_backfill_to_duckling.record_backfill_outcome"),
            patch("posthog.dags.events_backfill_to_duckling.stale_running_partitions", return_value=[]),
            patch("posthog.dags.events_backfill_to_duckling.resolve_team_earliest_event_date") as mock_ge,
        ):
            mock_tz.now.return_value = now
            mock_list_rows.return_value = backfills
            mock_projection.objects.unscoped.return_value.filter.return_value.values_list.return_value = []
            if isinstance(get_earliest, list):
                mock_ge.side_effect = [value.date() if isinstance(value, datetime) else value for value in get_earliest]
            else:
                mock_ge.return_value = get_earliest.date() if isinstance(get_earliest, datetime) else get_earliest

            instance = DagsterInstance.ephemeral()
            if existing:
                instance.add_dynamic_partitions("duckling_events_backfill", list(existing))

            context = build_sensor_context(instance=instance)
            if get_runs is not None:
                with patch.object(instance, "get_runs", return_value=get_runs):
                    result = duckling_events_full_backfill_sensor(context)
            else:
                result = duckling_events_full_backfill_sensor(context)
            return result, mock_ge

    def test_round_robin_interleaves_teams(self):
        # Two teams with the same range → emission alternates team by month index, so the
        # FIFO queue drains both fairly rather than finishing team 1's whole history first.
        # The current month (2020-03) is excluded — it's the daily sensor's job.
        backfills = [self._bf(1), self._bf(2)]
        result, _ = self._run_full_sensor(
            backfills, now=datetime(2020, 3, 10, 12, 0, 0), get_earliest=datetime(2020, 1, 1)
        )
        keys = [rr.partition_key for rr in result.run_requests]
        assert keys == ["1_2020-01", "2_2020-01", "1_2020-02", "2_2020-02"]
        # Every full-backfill run is tagged so the next tick's in-flight count excludes daily runs.
        assert all(rr.tags.get("duckling_backfill_type") == "full" for rr in result.run_requests)

    def test_excludes_current_in_progress_month(self):
        # The full backfill stops at the end of last month; the current, in-progress month
        # (2020-03) is owned by the daily sensor and must never be emitted as a monthly
        # partition (it would race the daily runs for the same team-days).
        result, _ = self._run_full_sensor(
            [self._bf(1, earliest=date(2020, 1, 1))],
            now=datetime(2020, 3, 10, 12, 0, 0),
            get_earliest=None,
        )
        keys = [rr.partition_key for rr in result.run_requests]
        assert keys == ["1_2020-01", "1_2020-02"]

    def test_team_with_only_current_month_history_gets_nothing(self):
        # A team whose earliest event is in the current month has no complete month to
        # full-backfill, so the sensor emits nothing for it — the daily sensor covers it.
        result, _ = self._run_full_sensor(
            [self._bf(1, earliest=date(2020, 3, 2))],
            now=datetime(2020, 3, 10, 12, 0, 0),
            get_earliest=None,
        )
        assert result.run_requests == []

    def test_skips_existing_partitions(self):
        result, _ = self._run_full_sensor(
            [self._bf(1, earliest=date(2020, 1, 1))],
            now=datetime(2020, 3, 10, 12, 0, 0),
            get_earliest=None,  # earliest already cached → no lookup
            existing=["1_2020-01"],
        )
        keys = [rr.partition_key for rr in result.run_requests]
        assert "1_2020-01" not in keys
        assert keys == ["1_2020-02"]

    def test_does_not_requery_cached_earliest(self):
        result, mock_ge = self._run_full_sensor(
            [self._bf(1, earliest=date(2020, 1, 1))],
            now=datetime(2020, 2, 10, 12, 0, 0),
            get_earliest=None,
        )
        mock_ge.assert_not_called()
        assert [rr.partition_key for rr in result.run_requests] == ["1_2020-01"]

    def test_caps_earliest_lookups_per_tick(self):
        # 7 unresolved teams, cap is 5 → only 5 ClickHouse lookups this tick; the other two
        # stay unresolved and contribute no partitions until a later tick. Selection is
        # shuffled (budget fairness), so assert counts, not which teams won the budget.
        backfills = [self._bf(t) for t in range(1, 8)]
        result, mock_ge = self._run_full_sensor(
            backfills, now=datetime(2020, 2, 10, 12, 0, 0), get_earliest=datetime(2020, 1, 1)
        )
        assert mock_ge.call_count == 5
        teams_emitted = {rr.partition_key.split("_")[0] for rr in result.run_requests}
        assert len(teams_emitted) == 5
        # The contracts are frozen; scheduling used replacement values in this tick without
        # mutating the input snapshot returned by the facade.
        assert sum(1 for bf in backfills if bf.earliest_event_date is None) == 7

    def test_top_up_only_fills_to_target_depth(self):
        # 98 runs already in flight against the depth-100 target → only 2 slots free this tick.
        result, _ = self._run_full_sensor(
            [self._bf(1, earliest=date(2015, 1, 1))],
            now=datetime(2020, 3, 10, 12, 0, 0),
            get_earliest=None,
            get_runs=[MagicMock()] * 98,
        )
        assert len(result.run_requests) == 2

    def test_top_up_emits_nothing_when_queue_full(self):
        result, _ = self._run_full_sensor(
            [self._bf(1, earliest=date(2015, 1, 1))],
            now=datetime(2020, 3, 10, 12, 0, 0),
            get_earliest=None,
            get_runs=[MagicMock()] * 100,
        )
        assert len(result.run_requests) == 0

    def test_inflight_count_filters_by_full_backfill_tag(self):
        # The in-flight query must be scoped to full-backfill runs via the tag, so daily
        # runs on the shared job can't starve the top-up.
        from dagster import DagsterInstance, build_sensor_context

        with (
            patch("posthog.dags.events_backfill_to_duckling.timezone") as mock_tz,
            patch("posthog.dags.events_backfill_to_duckling.list_enabled_backfill_team_memberships") as mock_list_rows,
            patch("posthog.dags.events_backfill_to_duckling.stale_running_partitions", return_value=[]),
            patch("posthog.dags.events_backfill_to_duckling.resolve_team_earliest_event_date"),
        ):
            mock_tz.now.return_value = datetime(2020, 2, 10, 12, 0, 0)
            mock_list_rows.return_value = [self._bf(1, earliest=date(2020, 1, 1))]
            instance = DagsterInstance.ephemeral()
            context = build_sensor_context(instance=instance)
            with patch.object(instance, "get_runs", return_value=[]) as mock_get_runs:
                duckling_events_full_backfill_sensor(context)

        runs_filter = mock_get_runs.call_args.kwargs["filters"]
        assert runs_filter.tags == {"duckling_backfill_type": "full"}

    def test_pushes_freshly_resolved_earliest_date_to_control_plane(self):
        # The resolved date is persisted onto the team's duckgres control-plane row — the
        # sensors' read source.
        backfill = self._bf(1)
        with patch("products.managed_warehouse.backend.facade.api.update_team_earliest_event_date") as mock_push:
            self._run_full_sensor([backfill], now=datetime(2020, 8, 10, 12, 0, 0), get_earliest=datetime(2020, 6, 15))
        mock_push.assert_called_once_with(backfill.organization_id, 1, date(2020, 6, 15))

    def test_control_plane_push_failure_does_not_fail_tick(self):
        # The CP push is the persistence, but it is best-effort within a tick: a push
        # blowing up must not fail the tick — the row stays unresolved and is retried.
        backfill = self._bf(1)
        with patch(
            "products.managed_warehouse.backend.facade.api.update_team_earliest_event_date",
            side_effect=Exception("cp down"),
        ):
            result, _ = self._run_full_sensor(
                [backfill], now=datetime(2020, 8, 10, 12, 0, 0), get_earliest=datetime(2020, 6, 15)
            )
        assert len(result.run_requests) > 0


class TestFullBackfillSensorCpEnumeration:
    # The sensor consumes typed facade memberships and persists resolved dates through the control plane.

    @staticmethod
    def _cp_row(team_id: int, earliest: date | None = None) -> ManagedWarehouseTeamMembership:
        schema_name = f"schema_{team_id}"
        return ManagedWarehouseTeamMembership(
            team_id=team_id,
            organization_id="org-a",
            schema_name=schema_name,
            enabled=True,
            backfill_enabled=True,
            table_names=ManagedWarehouseTableNames(
                events_table=f"events_{schema_name}",
                persons_table=f"persons_{schema_name}",
                data_imports_schema=f"posthog_data_imports_{schema_name}",
            ),
            earliest_event_date=earliest,
        )

    def _run_cp_sensor(self, cp_rows, *, now, get_earliest=None):
        from dagster import DagsterInstance, build_sensor_context

        with (
            patch(
                "posthog.dags.events_backfill_to_duckling.list_enabled_backfill_team_memberships",
                return_value=cp_rows,
            ),
            patch("posthog.dags.events_backfill_to_duckling.timezone") as mock_tz,
            patch("posthog.dags.events_backfill_to_duckling.ManagedWarehouseBackfillPartition") as mock_projection,
            patch("posthog.dags.events_backfill_to_duckling.record_backfill_outcome"),
            patch("posthog.dags.events_backfill_to_duckling.stale_running_partitions", return_value=[]),
            patch(
                "posthog.dags.events_backfill_to_duckling.resolve_team_earliest_event_date",
                return_value=get_earliest.date() if isinstance(get_earliest, datetime) else get_earliest,
            ),
            patch("products.managed_warehouse.backend.facade.api.update_team_earliest_event_date") as mock_push,
        ):
            mock_tz.now.return_value = now
            mock_projection.objects.unscoped.return_value.filter.return_value.values_list.return_value = []
            context = build_sensor_context(instance=DagsterInstance.ephemeral())
            result = duckling_events_full_backfill_sensor(context)
            return result, mock_push

    def test_enumerates_cp_and_persists_resolved_date_via_cp(self):
        result, mock_push = self._run_cp_sensor(
            [self._cp_row(1)], now=datetime(2020, 8, 10, 12, 0, 0), get_earliest=datetime(2020, 6, 15)
        )
        # The resolved date is persisted through the control plane (the CP rows expose
        # no save(); a django-style save would crash the tick).
        mock_push.assert_called_once_with("org-a", 1, date(2020, 6, 15))
        assert [rr.partition_key for rr in result.run_requests] == ["1_2020-06", "1_2020-07"]

    def test_cached_cp_date_is_not_re_resolved(self):
        result, mock_push = self._run_cp_sensor(
            [self._cp_row(1, earliest=date(2020, 6, 15))], now=datetime(2020, 8, 10, 12, 0, 0)
        )
        mock_push.assert_not_called()
        assert [rr.partition_key for rr in result.run_requests] == ["1_2020-06", "1_2020-07"]

    def test_cp_down_yields_empty_tick_without_raising(self):
        result, mock_push = self._run_cp_sensor(None, now=datetime(2020, 8, 10, 12, 0, 0))
        assert result.run_requests == []
        mock_push.assert_not_called()


class TestStaleRunOutcome:
    # A stuck-RUNNING row may only be resolved from a run that provably ended — resolving a live
    # or queued run would overwrite the terminal state its own process is about to write.
    @parameterized.expand(
        [
            ("lost_run", None, BackfillOutcome.FAILED),
            ("succeeded", "SUCCESS", BackfillOutcome.SUCCEEDED),
            ("failed", "FAILURE", BackfillOutcome.FAILED),
            ("canceled", "CANCELED", BackfillOutcome.FAILED),
            ("still_running", "STARTED", None),
            ("queued", "QUEUED", None),
        ]
    )
    def test_resolves_only_provably_ended_runs(self, _name, status_name, expected):
        from dagster import DagsterRunStatus

        run = None
        if status_name is not None:
            run = MagicMock()
            run.status = DagsterRunStatus[status_name]

        assert _stale_run_outcome(run) == expected


class TestDailyBackfillSensor:
    @staticmethod
    def _team(team_id: int):
        m = MagicMock()
        m.team_id = team_id
        return m

    @staticmethod
    def _daily_keys(team_id: int, start: date, end: date) -> list[str]:
        # Build expected partition keys the same way prod does (strftime), so a formatting bug
        # (e.g. a hand-rolled zero-pad that breaks on two-digit days) would be caught.
        keys = []
        d = start
        while d <= end:
            keys.append(f"{team_id}_{d.strftime('%Y-%m-%d')}")
            d += timedelta(days=1)
        return keys

    def _run_daily(self, backfills, *, now, existing=None, get_runs=None):
        from dagster import DagsterInstance, build_sensor_context

        with (
            patch("posthog.dags.events_backfill_to_duckling.timezone") as mock_tz,
            patch("posthog.dags.events_backfill_to_duckling.list_enabled_backfill_team_memberships") as mock_list_rows,
        ):
            mock_tz.now.return_value = now
            mock_list_rows.return_value = backfills

            instance = DagsterInstance.ephemeral()
            if existing:
                instance.add_dynamic_partitions("duckling_events_backfill", list(existing))

            context = build_sensor_context(instance=instance)
            if get_runs is not None:
                with patch.object(instance, "get_runs", return_value=get_runs):
                    return duckling_events_daily_backfill_sensor(context)
            return duckling_events_daily_backfill_sensor(context)

    def test_steady_state_creates_only_yesterday(self):
        # Established team already has every current-month day except yesterday → only
        # yesterday (2020-03-09) is new, matching the pre-catch-up behavior.
        existing = [f"1_2020-03-0{d}" for d in range(1, 9)]  # 2020-03-01 .. 2020-03-08
        result = self._run_daily([self._team(1)], now=datetime(2020, 3, 10, 12, 0, 0), existing=existing)
        assert [rr.partition_key for rr in result.run_requests] == ["1_2020-03-09"]

    def test_catches_up_current_month_for_newly_enabled_team(self):
        # A team with no existing partitions (just enabled) gets every current-month day from
        # the 1st through yesterday, closing the gap the full-backfill sensor won't cover.
        # now=the 15th so the range crosses the single/two-digit day boundary (01..14).
        result = self._run_daily([self._team(1)], now=datetime(2020, 3, 15, 12, 0, 0))
        keys = [rr.partition_key for rr in result.run_requests]
        assert keys == self._daily_keys(1, date(2020, 3, 1), date(2020, 3, 14))

    def test_first_of_month_is_noop(self):
        # On the 1st, yesterday is in the previous month (owned by that month's now-complete
        # full-backfill partition), so the daily sensor creates nothing.
        result = self._run_daily([self._team(1)], now=datetime(2020, 3, 1, 12, 0, 0))
        assert result.run_requests == []

    def test_retries_only_yesterday_not_older_days(self):
        # All current-month days already exist and their last run failed, but only yesterday
        # (2020-03-09) is retried — older caught-up days are left alone, keeping the per-tick
        # run lookup to one query per team.
        from dagster import DagsterRunStatus

        existing = [f"1_2020-03-0{d}" for d in range(1, 10)]  # 2020-03-01 .. 2020-03-09
        failed = MagicMock()
        failed.status = DagsterRunStatus.FAILURE
        failed.run_id = "deadbeefcafef00d"
        result = self._run_daily(
            [self._team(1)], now=datetime(2020, 3, 10, 12, 0, 0), existing=existing, get_runs=[failed]
        )
        keys = [rr.partition_key for rr in result.run_requests]
        assert keys == ["1_2020-03-09"]
        assert result.run_requests[0].run_key == "1_2020-03-09_retry_deadbeef"

    def test_catchup_is_bounded_per_tick_but_yesterday_always_emitted(self):
        # With the catch-up cap at 3 and two freshly enabled teams on 2020-03-05 (older days
        # 01/02/03, yesterday 04): the first team exhausts the cap with its three older days,
        # the second team's older days are dropped this tick, but BOTH teams still get
        # yesterday so freshness never starves behind the backlog.
        with patch(
            "posthog.dags.events_backfill_to_duckling.DAILY_BACKFILL_MAX_CATCHUP_PARTITIONS_PER_TICK",
            3,
        ):
            result = self._run_daily(
                [self._team(1), self._team(2)],
                now=datetime(2020, 3, 5, 12, 0, 0),
            )
        keys = [rr.partition_key for rr in result.run_requests]
        assert keys == [
            "1_2020-03-01",
            "1_2020-03-02",
            "1_2020-03-03",
            "1_2020-03-04",
            "2_2020-03-04",
        ]


_PERSONS_SENSOR_NOW = datetime(2026, 7, 1, 12, 0, 0, tzinfo=UTC)


class TestPersonsSensorRetryBackoff:
    @parameterized.expand(
        [
            *(
                (
                    f"{sensor_name}_{case}",
                    sensor,
                    partition_key,
                    interval,
                    failures,
                    age_intervals,
                    _PERSONS_SENSOR_NOW,
                    expected,
                )
                for sensor_name, sensor, partition_key, interval in [
                    ("daily", duckling_persons_daily_backfill_sensor, "7_2026-06-30", 3600),
                    ("full", duckling_persons_full_backfill_sensor, "7", 600),
                ]
                for case, failures, age_intervals, expected in [
                    ("first_failure_waits_one_interval", 1, 0.9, False),
                    ("first_failure_retries_after_one_interval", 1, 1.1, True),
                    ("wait_doubles_with_each_failure", 6, 31.9, False),
                ]
            ),
            (
                "daily_last_tick_of_the_day_retries_during_the_backoff",
                duckling_persons_daily_backfill_sensor,
                "7_2026-06-30",
                3600,
                4,
                5.3,
                datetime(2026, 7, 1, 23, 30, 0, tzinfo=UTC),
                True,
            ),
        ]
    )
    def test_failed_run_retries_after_a_backoff(
        self, _name, sensor, partition_key, interval, failures, age_intervals, now, expected
    ):
        from dagster import DagsterInstance, DagsterRun, SensorResult, build_sensor_context

        with DagsterInstance.ephemeral() as instance:
            instance.add_dynamic_partitions("duckling_persons_backfill", [partition_key])
            with time_machine.travel(now - timedelta(seconds=interval * age_intervals), tick=False):
                for i in range(failures):
                    run = instance.add_run(
                        DagsterRun(
                            job_name="duckling_persons_backfill_job",
                            run_id=f"failed-{i}",
                            tags={"dagster/partition": partition_key},
                        )
                    )
                    instance.report_run_failed(run)
            with (
                time_machine.travel(now, tick=False),
                patch(
                    "posthog.dags.events_backfill_to_duckling.list_enabled_backfill_team_memberships",
                    return_value=[MagicMock(team_id=7)],
                ),
                patch("posthog.dags.events_backfill_to_duckling.ManagedWarehouseBackfillPartition"),
                patch("posthog.dags.events_backfill_to_duckling._repair_stale_running_statuses"),
                patch("posthog.dags.events_backfill_to_duckling.record_backfill_outcome"),
            ):
                result = sensor(build_sensor_context(instance=instance))

        assert isinstance(result, SensorResult)
        assert [r.partition_key for r in result.run_requests or []] == ([partition_key] if expected else [])


class TestGetClusterRetry:
    @patch("tenacity.nap.time.sleep")
    @patch("posthog.dags.events_backfill_to_duckling.get_cluster")
    def test_retries_on_timeout_then_succeeds(self, mock_get_cluster, mock_sleep):
        mock_cluster = MagicMock()
        mock_get_cluster.side_effect = [
            TimeoutError("timed out"),
            TimeoutError("timed out"),
            mock_cluster,
        ]

        result = _get_cluster()

        assert result is mock_cluster
        assert mock_get_cluster.call_count == 3

    @patch("tenacity.nap.time.sleep")
    @patch("posthog.dags.events_backfill_to_duckling.get_cluster")
    def test_raises_non_retryable_exception_immediately(self, mock_get_cluster, mock_sleep):
        mock_get_cluster.side_effect = ValueError("bad config")

        with pytest.raises(ValueError, match="bad config"):
            _get_cluster()

        assert mock_get_cluster.call_count == 1

    @patch("tenacity.nap.time.sleep")
    @patch("posthog.dags.events_backfill_to_duckling.get_cluster")
    def test_raises_after_max_retries_exhausted(self, mock_get_cluster, mock_sleep):
        mock_get_cluster.side_effect = TimeoutError("timed out")

        with pytest.raises(TimeoutError):
            _get_cluster()

        assert mock_get_cluster.call_count == 3


class TestDuckLakeAddDataFilesPartitioning:
    """Integration tests proving that ducklake_add_data_files succeeds/fails
    based on whether the S3 path Hive keys match the table's partition fields.

    These tests use a real DuckLake catalog (local DuckDB file) to exercise
    the exact code path that produces the "invalid partition value" error.
    """

    @pytest.fixture
    def ducklake_env(self, tmp_path):
        """Create a DuckLake catalog with a partitioned events table and a sample parquet file."""
        catalog_path = str(tmp_path / "test.ducklake")
        data_path = str(tmp_path / "data")
        os.makedirs(data_path)

        conn = duckdb.connect()
        conn.execute("INSTALL ducklake")
        conn.execute("LOAD ducklake")
        conn.execute(f"ATTACH 'ducklake:{catalog_path}' AS test_lake (DATA_PATH '{data_path}')")
        conn.execute("CREATE SCHEMA IF NOT EXISTS test_lake.posthog")
        conn.execute(EVENTS_TABLE_DDL.format(catalog="test_lake", table="events"))
        conn.execute(
            "ALTER TABLE test_lake.posthog.events "
            "SET PARTITIONED BY (year(timestamp), month(timestamp), day(timestamp))"
        )

        # Write a minimal parquet file with the same columns as the events table
        parquet_dir = str(tmp_path / "parquet")
        os.makedirs(parquet_dir)
        conn.execute(f"""
            COPY (
                SELECT
                    'abc-123'::VARCHAR AS uuid,
                    '$pageview'::VARCHAR AS event,
                    '{{}}'::VARCHAR AS properties,
                    '2026-03-30 12:00:00+00'::TIMESTAMPTZ AS timestamp,
                    2::BIGINT AS team_id,
                    2::BIGINT AS project_id,
                    'user1'::VARCHAR AS distinct_id,
                    ''::VARCHAR AS elements_chain,
                    '2026-03-30 12:00:00+00'::TIMESTAMPTZ AS created_at,
                    'person-1'::VARCHAR AS person_id,
                    '2026-03-30 12:00:00+00'::TIMESTAMPTZ AS person_created_at,
                    '{{}}'::VARCHAR AS person_properties,
                    '{{}}'::VARCHAR AS group0_properties,
                    '{{}}'::VARCHAR AS group1_properties,
                    '{{}}'::VARCHAR AS group2_properties,
                    '{{}}'::VARCHAR AS group3_properties,
                    '{{}}'::VARCHAR AS group4_properties,
                    '2026-03-30 12:00:00+00'::TIMESTAMPTZ AS group0_created_at,
                    '2026-03-30 12:00:00+00'::TIMESTAMPTZ AS group1_created_at,
                    '2026-03-30 12:00:00+00'::TIMESTAMPTZ AS group2_created_at,
                    '2026-03-30 12:00:00+00'::TIMESTAMPTZ AS group3_created_at,
                    '2026-03-30 12:00:00+00'::TIMESTAMPTZ AS group4_created_at,
                    'full'::VARCHAR AS person_mode,
                    false::BOOLEAN AS historical_migration,
                    '2026-03-30 12:00:00+00'::TIMESTAMPTZ AS _inserted_at
            ) TO '{parquet_dir}/events.parquet' (FORMAT PARQUET)
        """)

        yield conn, parquet_dir

        conn.close()

    def test_new_path_format_succeeds(self, ducklake_env):
        """Path with plain team_id + Hive year/month/day keys: 3 partition values = 3 fields."""
        conn, parquet_dir = ducklake_env

        # Simulate the new path format: {team_id}/year={year}/month={month}/day={day}/
        dest = os.path.join(parquet_dir, "2", "year=2026", "month=03", "day=30")
        os.makedirs(dest)
        os.link(
            os.path.join(parquet_dir, "events.parquet"),
            os.path.join(dest, "run1.parquet"),
        )

        path = os.path.join(dest, "run1.parquet")
        conn.execute(f"CALL ducklake_add_data_files('test_lake', 'events', '{path}', schema => 'posthog')")

        # Verify the data is queryable
        result = conn.execute("SELECT count(*) FROM test_lake.posthog.events").fetchone()
        assert result[0] == 1

    def test_old_path_format_with_hive_team_id_fails(self, ducklake_env):
        """Path with Hive team_id=X: 4 partition values vs 3 fields -> error."""
        conn, parquet_dir = ducklake_env

        # Simulate the old path format: team_id={team_id}/year={year}/month={month}/day={day}/
        dest = os.path.join(parquet_dir, "team_id=2", "year=2026", "month=03", "day=30")
        os.makedirs(dest)
        os.link(
            os.path.join(parquet_dir, "events.parquet"),
            os.path.join(dest, "run1.parquet"),
        )

        path = os.path.join(dest, "run1.parquet")
        with pytest.raises(duckdb.InvalidInputException, match="invalid partition value"):
            conn.execute(f"CALL ducklake_add_data_files('test_lake', 'events', '{path}', schema => 'posthog')")

    def test_plain_path_no_hive_keys_fails(self, ducklake_env):
        """Path with no Hive keys at all: 0 partition values vs 3 fields -> error."""
        conn, parquet_dir = ducklake_env

        # Simulate the intermediate "fix" path format: {team_id}/{year}/{month}/{day}/
        dest = os.path.join(parquet_dir, "2", "2026", "03", "30")
        os.makedirs(dest)
        os.link(
            os.path.join(parquet_dir, "events.parquet"),
            os.path.join(dest, "run1.parquet"),
        )

        path = os.path.join(dest, "run1.parquet")
        with pytest.raises(duckdb.InvalidInputException, match="invalid partition value"):
            conn.execute(f"CALL ducklake_add_data_files('test_lake', 'events', '{path}', schema => 'posthog')")

    def test_hive_partitioning_false_with_plain_path_still_fails(self, ducklake_env):
        """hive_partitioning => false skips parsing entirely: 0 partition values vs 3 fields -> error."""
        conn, parquet_dir = ducklake_env

        dest = os.path.join(parquet_dir, "2", "2026", "03", "30")
        os.makedirs(dest, exist_ok=True)
        os.link(
            os.path.join(parquet_dir, "events.parquet"),
            os.path.join(dest, "run2.parquet"),
        )

        path = os.path.join(dest, "run2.parquet")
        with pytest.raises(duckdb.InvalidInputException, match="invalid partition value"):
            conn.execute(
                f"CALL ducklake_add_data_files('test_lake', 'events', '{path}',"
                f" schema => 'posthog', hive_partitioning => false)"
            )


class TestDucklingConcurrencyTags:
    # The combined events+persons cap is enforced on the shared key in the charts
    # Dagster deployment settings. If either backfill drops the shared tag, the
    # cap silently stops applying to it — guard against that here.
    @parameterized.expand(
        [
            ("events", EVENTS_CONCURRENCY_TAG),
            ("persons", PERSONS_CONCURRENCY_TAG),
        ]
    )
    def test_backfill_carries_shared_concurrency_key(self, _name, tag_dict):
        ((shared_key, shared_value),) = DUCKLING_BACKFILL_CONCURRENCY_TAG.items()
        assert tag_dict[shared_key] == shared_value


class TestConnectionDropped:
    """_connection_dropped decides which errors mean "the worker/connection went
    away, reconnect to a fresh worker" vs. a real SQL error that must propagate.
    """

    @parameterized.expand(
        [
            ("connection_exception", psycopg.errors.ConnectionException()),
            ("server_closed", psycopg.OperationalError("server closed the connection unexpectedly")),
            ("connection_lost", psycopg.OperationalError("connection to server was lost")),
        ]
    )
    def test_operational_error_connection_loss_is_dropped(self, _label, exc):
        assert _connection_dropped(exc) is True

    @parameterized.expand(
        [
            # The exact shape the control plane surfaced when the backfill worker
            # pod died mid-DELETE (gRPC Unavailable wrapping a reset socket).
            ("reset", "flight execute update: rpc error: code = Unavailable desc = ...: connection reset by peer"),
            ("refused", "transport: Error while dialing: dial tcp 10.0.0.1:8816: connect: connection refused"),
            ("unavailable", "rpc error: code = Unavailable"),
            ("reading", "error reading from server"),
        ]
    )
    def test_internal_error_worker_gone_is_dropped(self, _label, msg):
        assert _connection_dropped(psycopg.InternalError(msg)) is True

    @parameterized.expand(
        [
            ("constraint", "Constraint Error: duplicate key value"),
            ("generic_unavailable", "Catalog Error: schema unavailable for team"),
            # duckgres prefixes EVERY worker-side SQL error with "flight execute",
            # so these are flight-wrapped genuine engine errors. They must NOT be
            # classified as transport drops (else they'd be retried 4x). This pins
            # that we match on transport phrases, not the "flight execute" prefix.
            (
                "flight_wrapped_oom",
                "flight execute update: rpc error: code = Internal desc = Out of Memory Error: "
                "failed to allocate 4.0 GiB (limit 16.0 GiB)",
            ),
            (
                "flight_wrapped_binder",
                "flight execute: rpc error: code = InvalidArgument desc = Binder Error: "
                'Referenced column "nope" not found',
            ),
        ]
    )
    def test_internal_error_real_sql_error_is_not_dropped(self, _label, msg):
        # A genuine engine error (not a transport failure) must propagate, not retry.
        assert _connection_dropped(psycopg.InternalError(msg)) is False

    def test_internal_error_non_unavailable_transport_drop_is_dropped(self):
        # A torn stream can carry a gRPC code other than Unavailable; the
        # transport-phrase markers (here "transport:") still catch it.
        msg = "flight execute: rpc error: code = Internal desc = transport: error while reading: EOF"
        assert _connection_dropped(psycopg.InternalError(msg)) is True

    @parameterized.expand(
        [
            # duckgres reaps a client session that idled past duckgres.idle_timeout
            # (the backfill holds its connection across the ClickHouse->S3 export).
            # It sends a FATAL 57P05 before closing; older builds just dropped the
            # socket, which landed in the transport-marker branch instead. The two
            # halves of that classification are guarded independently below, so
            # neither can regress while the other keeps these cases green.
            #
            # The real observed shape: sqlstate AND message both present.
            (
                "idle_session_timeout",
                psycopg.errors.IdleSessionTimeout(
                    "terminating connection due to idle timeout (duckgres.idle_timeout is 5m0s)"
                ),
            ),
            # Message alone, no sqlstate — psycopg surfacing the text without a
            # parsed ErrorResponse. Guards the _CONNECTION_DROPPED_MARKERS entry.
            (
                "idle_timeout_message_without_sqlstate",
                psycopg.OperationalError("terminating connection due to idle timeout (duckgres.idle_timeout is 5m0s)"),
            ),
            # Sqlstate alone. PostgreSQL's own idle_session_timeout wording is
            # hyphenated ("idle-session timeout") and so does NOT match the
            # duckgres-shaped marker — which is exactly why this guards the
            # _CONNECTION_DROPPED_SQLSTATES entry on its own.
            (
                "idle_session_timeout_sqlstate_without_marker",
                psycopg.errors.IdleSessionTimeout("terminating connection due to idle-session timeout"),
            ),
        ]
    )
    def test_idle_session_reap_is_dropped(self, _label, exc):
        # Safest possible replay: the session was idle, so no statement was in
        # flight and a retry cannot double-apply.
        assert _connection_dropped(exc) is True

    @parameterized.expand(
        [
            ("disk_full", psycopg.errors.DiskFull()),
            ("undefined_table", psycopg.errors.UndefinedTable()),
            ("value_error", ValueError("nope")),
            # Classification-gap pins (current intended behavior): a server-side
            # statement cancel and a bare InterfaceError with no transport marker
            # are NOT treated as worker-drops — they propagate rather than retry.
            ("query_canceled", psycopg.errors.QueryCanceled("canceling statement due to user request")),
            ("bare_interface_error", psycopg.InterfaceError("the connection is closed")),
        ]
    )
    def test_non_connection_errors_are_not_dropped(self, _label, exc):
        assert _connection_dropped(exc) is False


# The exact shape duckgres surfaces when S3 5xx/throttles mid-glob (HTTP GET listing the run's
# files); a ProgrammingError, NOT a connection drop — so it needs its own retry path.
_S3_503_GLOB_ERROR = psycopg.errors.SyntaxErrorOrAccessRuleViolation(
    "rpc error: code = Unknown desc = HTTP Error: HTTP GET error reading "
    "'s3://posthog-duckling-x-mw-prod-us/backfill/events/55513/year=2019/month=12/day=21/abc_' "
    "in region 'us-east-1' (HTTP 503 Service Unavailable)"
)


class TestIsTransientS3Error:
    """_is_transient_s3_error retries S3 5xx/throttles surfaced through the PG wire, but only
    when the message is genuinely about object storage (so a plain SQL error can't match)."""

    @parameterized.expand(
        [
            ("glob_503", _S3_503_GLOB_ERROR),
            (
                "add_files_500",
                psycopg.errors.InternalError(
                    "HTTP Error: HTTP GET error reading 's3://b/f.parquet' (HTTP 500 InternalError)"
                ),
            ),
            (
                "slowdown_throttle",
                psycopg.OperationalError("HTTP PUT error writing 's3://b/f' (HTTP 503 SlowDown: Please reduce ...)"),
            ),
            ("too_many_requests", psycopg.errors.InternalError("HTTP GET 's3://b/x' HTTP 429 Too Many Requests")),
        ]
    )
    def test_transient_s3_errors_are_retryable(self, _label, exc):
        assert _is_transient_s3_error(exc) is True

    @parameterized.expand(
        [
            # 404/403 are permanent S3 responses — not retryable.
            ("not_found", psycopg.errors.InternalError("HTTP GET error reading 's3://b/missing' (HTTP 404 Not Found)")),
            ("access_denied", psycopg.errors.InternalError("HTTP GET 's3://b/x' (HTTP 403 Forbidden)")),
            # A genuine SQL error that merely contains a number must not match (no S3/HTTP token).
            ("sql_error_with_500", psycopg.errors.SyntaxErrorOrAccessRuleViolation("error near column 500")),
            ("binder_error", psycopg.errors.InternalError("Binder Error: Referenced column not found")),
            # 503 text without any object-storage context must not match either.
            ("bare_503", psycopg.OperationalError("service had 503 issues")),
        ]
    )
    def test_non_transient_errors_are_not_retryable(self, _label, exc):
        assert _is_transient_s3_error(exc) is False


class TestConnectDuckgres:
    """_connect_duckgres pins the session to UTC so ranged DELETEs align with the UTC day
    the export wrote, but never fails a connection if the server can't set it."""

    @patch("posthog.dags.events_backfill_to_duckling.make_duckgres_conninfo", return_value="conninfo")
    @patch("posthog.dags.events_backfill_to_duckling.psycopg.connect")
    def test_sets_utc_timezone_on_connect(self, mock_connect, _conninfo):
        conn = MagicMock()
        mock_connect.return_value = conn

        result = _connect_duckgres(DucklingTarget(team_id=2, organization_id="org-1", bucket="bkt", bucket_region="r"))

        assert result is conn
        conn.execute.assert_called_once_with("SET TimeZone='UTC'")

    @patch("posthog.dags.events_backfill_to_duckling.make_duckgres_conninfo", return_value="conninfo")
    @patch("posthog.dags.events_backfill_to_duckling.psycopg.connect")
    def test_timezone_set_failure_does_not_break_connection(self, mock_connect, _conninfo):
        conn = MagicMock()
        conn.execute.side_effect = Exception("unknown setting TimeZone")
        mock_connect.return_value = conn

        # Swallowed: the connection is still returned, not dropped.
        result = _connect_duckgres(DucklingTarget(team_id=2, organization_id="org-1", bucket="bkt", bucket_region="r"))
        assert result is conn

    @parameterized.expand(
        [
            ("managed_host_without_organization", "org-1.dw.us.postwh.com", _DUCKGRES_REFUSAL, "no organization"),
            ("host_not_managed", "10.0.0.5", _DUCKGRES_REFUSAL, "not a managed warehouse hostname"),
            ("connect_timed_out", "org-1.dw.us.postwh.com", "connection timeout expired", None),
        ]
    )
    @patch("tenacity.nap.time.sleep")
    @patch("posthog.dags.events_backfill_to_duckling.make_duckgres_conninfo")
    @patch("posthog.dags.events_backfill_to_duckling.psycopg.connect")
    def test_retries_a_failed_connect_unless_duckgres_refuses_the_hostname(
        self, _name, host, message, refusal, mock_connect, mock_conninfo, _sleep
    ):
        conn = MagicMock()
        mock_conninfo.return_value = f"host={host} dbname=ducklake"
        mock_connect.side_effect = [psycopg.OperationalError(f"connection failed: FATAL:  {message}"), conn]
        target = DucklingTarget(team_id=2, organization_id="org-1", bucket="bkt", bucket_region="r")

        if refusal is None:
            assert _connect_duckgres(target) is conn
        else:
            with pytest.raises(DuckgresConnectionRefused, match=refusal) as raised:
                _connect_duckgres(target)
            assert isinstance(raised.value, DuckgresOrganizationUnavailable) == (host != "10.0.0.5")
        assert mock_connect.call_count == (2 if refusal is None else 1)


class TestDuckgresSessionRetry:
    """_DuckgresSession reconnects to a fresh worker on a mid-statement connection
    drop and replays the (idempotent) op, giving up only after MAX_ATTEMPTS.
    """

    @patch("posthog.dags.events_backfill_to_duckling.time.sleep")
    @patch("posthog.dags.events_backfill_to_duckling._connect_duckgres")
    def test_success_runs_once_without_reconnect(self, mock_connect, _sleep):
        mock_connect.return_value = MagicMock()
        session = _DuckgresSession(MagicMock(), MagicMock())
        op = MagicMock(return_value="ok")

        assert session.run("op", op) == "ok"
        assert op.call_count == 1
        assert mock_connect.call_count == 1  # only the initial connect

    @patch("posthog.dags.events_backfill_to_duckling.time.sleep")
    @patch("posthog.dags.events_backfill_to_duckling._connect_duckgres")
    def test_reconnects_then_succeeds(self, mock_connect, _sleep):
        mock_connect.side_effect = [MagicMock(), MagicMock(), MagicMock()]
        session = _DuckgresSession(MagicMock(), MagicMock())
        op = MagicMock(
            side_effect=[
                psycopg.OperationalError("server closed the connection unexpectedly"),
                psycopg.InternalError("connection reset by peer"),
                "ok",
            ]
        )

        assert session.run("op", op) == "ok"
        assert op.call_count == 3
        assert mock_connect.call_count == 3  # 1 initial + 2 reconnects

    @patch("posthog.dags.events_backfill_to_duckling.time.sleep")
    @patch("posthog.dags.events_backfill_to_duckling._connect_duckgres")
    def test_gives_up_and_reraises_after_max_attempts(self, mock_connect, _sleep):
        mock_connect.return_value = MagicMock()
        session = _DuckgresSession(MagicMock(), MagicMock())
        op = MagicMock(side_effect=psycopg.OperationalError("connection to server was lost"))

        with pytest.raises(psycopg.OperationalError):
            session.run("op", op)
        assert op.call_count == _DuckgresSession.MAX_ATTEMPTS
        # initial connect + (MAX_ATTEMPTS - 1) reconnects; the last attempt does not reconnect
        assert mock_connect.call_count == _DuckgresSession.MAX_ATTEMPTS

    @patch("posthog.dags.events_backfill_to_duckling.time.sleep")
    @patch("posthog.dags.events_backfill_to_duckling._connect_duckgres")
    def test_non_connection_error_propagates_immediately(self, mock_connect, _sleep):
        mock_connect.return_value = MagicMock()
        session = _DuckgresSession(MagicMock(), MagicMock())
        op = MagicMock(side_effect=psycopg.InternalError("Constraint Error: duplicate key value"))

        with pytest.raises(psycopg.InternalError):
            session.run("op", op)
        assert op.call_count == 1
        assert mock_connect.call_count == 1  # no reconnect on a real SQL error

    @patch("posthog.dags.events_backfill_to_duckling.time.sleep")
    @patch("posthog.dags.events_backfill_to_duckling._connect_duckgres")
    def test_replay_runs_against_fresh_connection(self, mock_connect, _sleep):
        # The whole point of the fix: each replay must execute against the NEW
        # worker connection, not the dead one, and the prior connection must be
        # closed on reconnect.
        conn0, conn1, conn2 = MagicMock(name="conn0"), MagicMock(name="conn1"), MagicMock(name="conn2")
        mock_connect.side_effect = [conn0, conn1, conn2]
        session = _DuckgresSession(MagicMock(), MagicMock())

        seen_conns = []

        def op(conn):
            seen_conns.append(conn)
            if len(seen_conns) < 3:
                raise psycopg.InternalError("connection reset by peer")
            return "ok"

        assert session.run("op", op) == "ok"
        # attempt 1 → conn0 (initial), attempt 2 → conn1 (reconnect), attempt 3 → conn2
        assert seen_conns == [conn0, conn1, conn2]
        # _reconnect closes the prior (dead) connection before acquiring a fresh one
        conn0.close.assert_called_once()
        conn1.close.assert_called_once()

    @patch("posthog.dags.events_backfill_to_duckling.time.sleep")
    @patch("posthog.dags.events_backfill_to_duckling._connect_duckgres")
    def test_transient_s3_retries_on_same_connection(self, mock_connect, _sleep):
        # A transient S3 5xx is the worker hiccuping on object storage, not a worker drop —
        # so it replays on the SAME connection (no reconnect) and eventually succeeds.
        mock_connect.return_value = MagicMock()
        session = _DuckgresSession(MagicMock(), MagicMock())
        op = MagicMock(side_effect=[_S3_503_GLOB_ERROR, _S3_503_GLOB_ERROR, "ok"])

        assert session.run("register", op) == "ok"
        assert op.call_count == 3
        assert mock_connect.call_count == 1  # initial connect only — never reconnected

    @patch("posthog.dags.events_backfill_to_duckling.time.sleep")
    @patch("posthog.dags.events_backfill_to_duckling._connect_duckgres")
    def test_transient_s3_gives_up_after_max_attempts(self, mock_connect, _sleep):
        mock_connect.return_value = MagicMock()
        session = _DuckgresSession(MagicMock(), MagicMock())
        op = MagicMock(side_effect=_S3_503_GLOB_ERROR)

        with pytest.raises(psycopg.errors.SyntaxErrorOrAccessRuleViolation):
            session.run("register", op)
        assert op.call_count == _DuckgresSession.MAX_ATTEMPTS
        assert mock_connect.call_count == 1  # never reconnects for an S3 hiccup

    @patch("posthog.dags.events_backfill_to_duckling.time.sleep")
    @patch("posthog.dags.events_backfill_to_duckling._connect_duckgres")
    def test_serialization_failure_retries_on_same_connection(self, mock_connect, _sleep):
        mock_connect.return_value = MagicMock()
        session = _DuckgresSession(MagicMock(), MagicMock())
        op = MagicMock(side_effect=[psycopg.errors.SerializationFailure("could not serialize access"), "ok"])

        assert session.run("register", op, retry_serialization=True) == "ok"
        assert op.call_count == 2
        assert mock_connect.call_count == 1

    @patch("posthog.dags.events_backfill_to_duckling.time.sleep")
    @patch("posthog.dags.events_backfill_to_duckling._connect_duckgres")
    def test_serialization_failure_without_opt_in_propagates(self, mock_connect, _sleep):
        mock_connect.return_value = MagicMock()
        session = _DuckgresSession(MagicMock(), MagicMock())
        op = MagicMock(side_effect=psycopg.errors.SerializationFailure("could not serialize access"))

        with pytest.raises(psycopg.errors.SerializationFailure):
            session.run("register", op)
        assert op.call_count == 1
        assert mock_connect.call_count == 1

    @patch("posthog.dags.events_backfill_to_duckling._mint_backfill_service_credential", return_value=None)
    @patch(
        "posthog.dags.events_backfill_to_duckling._glob_run_files",
        return_value=["s3://bkt/backfill/events/2/year=2026/month=06/day=17/run1.parquet"],
    )
    @patch("posthog.dags.events_backfill_to_duckling.time.sleep")
    @patch("posthog.dags.events_backfill_to_duckling._connect_duckgres")
    def test_commit_serialization_failure_replays_the_whole_replacement(
        self, mock_connect, _sleep, _glob_run_files, _mint_credential
    ):
        events: list[str] = []

        class _CommitConflictConnection:
            commits = 0

            def execute(self, statement: object) -> None:
                events.append("add")

            @contextmanager
            def transaction(self) -> Iterator[None]:
                events.append("begin")
                try:
                    yield
                except Exception:
                    events.append("rollback")
                    raise
                self.commits += 1
                if self.commits == 1:
                    events.append("conflict")
                    raise psycopg.errors.SerializationFailure("could not serialize access due to concurrent update")
                events.append("commit")

        conn = _CommitConflictConnection()
        mock_connect.return_value = conn
        target = DucklingTarget(team_id=2, organization_id="org-1", bucket="bkt", bucket_region="us-east-1")
        session = _DuckgresSession(MagicMock(), target)

        def replace(connection: psycopg.Connection[Any]) -> int:
            return register_files_with_duckling(
                MagicMock(),
                target,
                "s3://bkt/backfill/events/2/year=2026/month=06/day=17/run1_*.parquet",
                DucklingBackfillConfig(),
                connection,
                before_register=lambda: events.append("delete"),
                transaction=True,
            )

        assert session.run("register events files 2026-06-17", replace, retry_serialization=True) == 1
        assert events == ["begin", "delete", "add", "conflict", "begin", "delete", "add", "commit"]
        assert mock_connect.call_count == 1


class TestDuckgresSessionServiceCredential:
    # Fixed datetimes, never datetime.now(): these payloads are what the CP
    # hands a session, and the session's refresh decision is "expiry vs now"
    # — so a stale credential is one expired in the PAST (fixed: far behind)
    # and a fresh credential is one comfortably in the FUTURE (fixed: far
    # ahead). Deterministic under any wall clock.
    _STALE_EXPIRY = datetime(2020, 1, 1, tzinfo=UTC)
    _FRESH_EXPIRY = datetime(2040, 1, 1, tzinfo=UTC)
    _FIRST_CREDENTIAL_ID = "svc_0123456789abcdef01234567"
    _SECOND_CREDENTIAL_ID = "svc_89abcdef0123456789abcdef"
    _CONNECT = ServiceCredentialConnect(
        host="019740a8-ac01-0000-cad1-4626cafbc273.dw.us.postwh.com",
        port=443,
        database="ducklake",
        sslmode="require",
    )

    def _credential(
        self,
        credential_secret: str,
        *,
        credential_id: str,
        expires_at: datetime | None = None,
    ):
        return ServiceCredential(
            credential_id=credential_id,
            credential_secret=credential_secret,
            expires_at=expires_at or self._FRESH_EXPIRY,
            connect=self._CONNECT,
        )

    @patch("posthog.dags.events_backfill_to_duckling.mint_service_credential")
    @patch("posthog.dags.events_backfill_to_duckling._connect_duckgres")
    def test_mints_once_and_no_refresh_while_fresh(self, mock_connect, mock_mint):
        credential = self._credential("grant", credential_id=self._FIRST_CREDENTIAL_ID)
        mock_mint.return_value = credential
        mock_connect.return_value = MagicMock()
        target = DucklingTarget(team_id=2, organization_id="org-1", bucket="bkt", bucket_region="r")

        session = _DuckgresSession(MagicMock(), target)

        mock_mint.assert_called_once_with("org-1", 2, principal="dagster:events-backfill")
        session._reconnect()
        assert mock_mint.call_count == 1  # still fresh — no refresh
        assert mock_connect.call_args_list[1].kwargs["service_credential"] is credential

    @patch("posthog.dags.events_backfill_to_duckling.refresh_service_credential")
    @patch("posthog.dags.events_backfill_to_duckling.mint_service_credential")
    @patch("posthog.dags.events_backfill_to_duckling._connect_duckgres")
    def test_concurrent_sessions_with_same_principal_manage_distinct_credentials(
        self, mock_connect, mock_mint, mock_refresh
    ):
        mock_mint.side_effect = [
            self._credential("first-secret", credential_id=self._FIRST_CREDENTIAL_ID, expires_at=self._STALE_EXPIRY),
            self._credential(
                "second-secret",
                credential_id=self._SECOND_CREDENTIAL_ID,
                expires_at=self._STALE_EXPIRY,
            ),
        ]
        mock_refresh.side_effect = [
            self._credential("first-refreshed", credential_id=self._FIRST_CREDENTIAL_ID),
            self._credential("second-refreshed", credential_id=self._SECOND_CREDENTIAL_ID),
        ]
        mock_connect.return_value = MagicMock()
        target = DucklingTarget(team_id=2, organization_id="org-1", bucket="bkt", bucket_region="r")

        first_session = _DuckgresSession(MagicMock(), target)
        second_session = _DuckgresSession(MagicMock(), target)
        first_session._reconnect()
        second_session._reconnect()

        assert mock_mint.call_args_list == [
            call("org-1", 2, principal="dagster:events-backfill"),
            call("org-1", 2, principal="dagster:events-backfill"),
        ]
        assert [call.kwargs["service_credential"].credential_id for call in mock_connect.call_args_list] == [
            self._FIRST_CREDENTIAL_ID,
            self._SECOND_CREDENTIAL_ID,
            self._FIRST_CREDENTIAL_ID,
            self._SECOND_CREDENTIAL_ID,
        ]
        assert mock_refresh.call_args_list == [
            call("org-1", self._FIRST_CREDENTIAL_ID),
            call("org-1", self._SECOND_CREDENTIAL_ID),
        ]

    @patch("posthog.dags.events_backfill_to_duckling.refresh_service_credential")
    @patch("posthog.dags.events_backfill_to_duckling._connect_duckgres")
    @patch("posthog.dags.events_backfill_to_duckling.mint_service_credential")
    def test_reconnect_refreshes_expired_credential(self, mock_mint, mock_connect, mock_refresh):
        # A session whose TTL lapses mid-run (long export, worker drops at
        # t+2h) must NOT present the dead credential on reconnect — the CP
        # rotates the SECRET for that credential_id on refresh. The same
        # identity comes back; with per-credential grants this refresh is
        # scoped to exactly the credential the session holds.
        stale = self._credential("stale", credential_id=self._FIRST_CREDENTIAL_ID, expires_at=self._STALE_EXPIRY)
        fresh = self._credential("fresh-secret", credential_id=self._FIRST_CREDENTIAL_ID)
        mock_mint.return_value = stale
        mock_refresh.return_value = fresh
        mock_connect.side_effect = [MagicMock(name="c0"), MagicMock(name="c1")]
        target = DucklingTarget(team_id=2, organization_id="org-1", bucket="bkt", bucket_region="r")

        session = _DuckgresSession(MagicMock(), target)
        session._reconnect()

        assert mock_mint.call_count == 1  # the initial session mint only — NO re-mint
        mock_refresh.assert_called_once_with("org-1", self._FIRST_CREDENTIAL_ID)
        assert mock_connect.call_args_list[1].kwargs["service_credential"] is fresh

    @patch("posthog.dags.events_backfill_to_duckling.mint_service_credential")
    @patch("posthog.dags.events_backfill_to_duckling._connect_duckgres")
    def test_falls_back_to_root_when_mint_unavailable(self, mock_connect, mock_mint):
        mock_mint.side_effect = ServiceCredentialUnavailable("cp down")
        mock_connect.return_value = MagicMock()
        target = DucklingTarget(team_id=2, organization_id="org-1", bucket="bkt", bucket_region="r")

        _DuckgresSession(MagicMock(), target)
        # The CP being down must not fail the run while root still works —
        # transitional path until DuckgresServer dies entirely.
        assert mock_connect.call_args_list[0].kwargs["service_credential"] is None

    @patch("posthog.dags.events_backfill_to_duckling.mint_service_credential")
    @patch("posthog.dags.events_backfill_to_duckling._connect_duckgres")
    def test_falls_back_to_root_on_unexpected_error(self, mock_connect, mock_mint):
        # Rollout reality: unexpected error SHAPES (import hiccups, settings
        # errors), not just the typed unavailable, degrade to root.
        mock_mint.side_effect = ValueError("weird cp response")
        mock_connect.return_value = MagicMock()
        target = DucklingTarget(team_id=2, organization_id="org-1", bucket="bkt", bucket_region="r")

        _DuckgresSession(MagicMock(), target)
        assert mock_connect.call_args_list[0].kwargs["service_credential"] is None


class TestDuckgresBackfillOptions:
    """_duckgres_backfill_options() builds the libpq startup `options` string that
    sizes/schedules the duckgres worker; it must request a small colocated worker
    when enabled and never emit a statement_timeout (removed on purpose).
    """

    def test_enabled_requests_small_colocated_worker(self):
        with patch("posthog.dags.events_backfill_to_duckling.DUCKGRES_WORKER_PROFILE_ENABLED", True):
            assert (
                _duckgres_backfill_options()
                == "-c duckgres.colocate=true -c duckgres.worker_cpu=4 -c duckgres.worker_memory=16Gi"
            )

    def test_disabled_returns_empty_string(self):
        # Disabled → no startup options → falls back to the default exclusive worker.
        with patch("posthog.dags.events_backfill_to_duckling.DUCKGRES_WORKER_PROFILE_ENABLED", False):
            assert _duckgres_backfill_options() == ""

    @parameterized.expand([("enabled", True), ("disabled", False)])
    def test_never_sets_statement_timeout(self, _label, enabled):
        # The 5-minute statement_timeout was removed deliberately; it must never
        # reappear in the options on either path (long OLAP backfills are the point).
        with patch("posthog.dags.events_backfill_to_duckling.DUCKGRES_WORKER_PROFILE_ENABLED", enabled):
            assert "statement_timeout" not in _duckgres_backfill_options()


def _mock_glob_conn(glob_files):
    """A psycopg-shaped mock whose glob() returns the given files."""
    conn = MagicMock()
    cur = MagicMock()
    cur.fetchall.return_value = [(f,) for f in glob_files]
    conn.cursor.return_value.__enter__.return_value = cur
    conn.cursor.return_value.__exit__.return_value = False
    return conn, cur


def _registered_call_strings(conn):
    """Render each ducklake_add_data_files CALL to its final SQL string."""
    return [call.args[0].as_string() for call in conn.execute.call_args_list]


class TestComputeFanout:
    """Fan-out is sized to each export's actual volume, not fixed."""

    @parameterized.expand(
        [
            ("empty", 0, 1_000_000, 256, 1),
            ("tiny", 5, 1_000_000, 256, 1),
            ("exactly_target", 1_000_000, 1_000_000, 256, 1),
            ("just_over_target", 1_000_001, 1_000_000, 256, 2),
            ("big_team_day", 72_000_000, 1_000_000, 256, 72),
            ("clamped_to_max", 10_000_000_000, 1_000_000, 256, 256),
            ("smaller_target_more_files", 10_000_000, 500_000, 256, 20),
            # Fail closed on non-positive (user-tunable) config — must not divide-by-zero.
            ("zero_target", 10_000_000, 0, 256, 1),
            ("negative_target", 10_000_000, -1, 256, 1),
            ("zero_max_fanout", 10_000_000, 1_000_000, 0, 1),
            ("negative_max_fanout", 10_000_000, 1_000_000, -5, 1),
        ]
    )
    def test_fanout(self, _label, row_count, target_rows, max_fanout, expected):
        assert _compute_fanout(row_count, target_rows, max_fanout) == expected

    def test_negative_row_count_is_single_file(self):
        assert _compute_fanout(-1, TARGET_ROWS_PER_FILE, MAX_S3_FILE_FANOUT) == 1


class TestExportClickhouseRetries:
    """Both ClickHouse calls on the export path — the row-count estimate and the export
    itself — must retry transient failures. (Guards against the @retry decorator drifting
    onto the pure _compute_fanout arithmetic, which can never raise.)"""

    @patch("tenacity.nap.time.sleep")
    def test_row_count_estimate_retries_then_succeeds(self, _sleep):
        client = MagicMock()
        client.execute.side_effect = [TimeoutError("transient"), [(123,)]]

        assert _estimate_export_row_count(client, "SELECT count() FROM events", {}) == 123
        assert client.execute.call_count == 2

    @patch("tenacity.nap.time.sleep")
    def test_export_retries_then_succeeds(self, _sleep):
        client = MagicMock()
        client.execute.side_effect = [TimeoutError("transient"), None]

        _execute_export_with_retry(client, "INSERT INTO FUNCTION s3(...)", {}, "info")
        assert client.execute.call_count == 2

    @patch("tenacity.nap.time.sleep")
    def test_source_provenance_guard_failure_is_not_retried(self, sleep):
        client = MagicMock()
        client.execute.side_effect = ClickHouseError(
            f"Code: 395. DB::Exception: {EVENTS_SOURCE_INSERTED_AT_PROVENANCE_GUARD_ERROR}"
        )

        with pytest.raises(ValueError, match="Cannot export source inserted_at"):
            _execute_export_with_retry(client, "INSERT INTO FUNCTION s3(...)", {}, "info")

        assert client.execute.call_count == 1
        sleep.assert_not_called()

    def test_compute_fanout_is_pure(self):
        # No client, no I/O — proves the decorator isn't (re)attached to the arithmetic.
        assert _compute_fanout(10_000_000, 1_000_000, 256) == 10


class TestExportFanOut:
    """The exports must size the fan-out to the team-day's row count, partition via
    PARTITION BY, and return a run-scoped glob that registration can enumerate."""

    @pytest.fixture
    def target(self):
        return DucklingTarget(team_id=2, organization_id="org-1", bucket="bkt", bucket_region="us-east-1")

    def _run_export(self, export_fn, target, row_count, config=None, settings=None, **kwargs):
        """Run an export with a stubbed count() result; return (insert_sql, glob, client)."""
        client = MagicMock()
        if kwargs.get("uses_source_inserted_at"):
            client.execute.side_effect = [
                [("default", "MergeTree", "")],
                [(row_count,)],
                None,
            ]
        else:
            # First execute is the count() estimate, second is the INSERT.
            client.execute.side_effect = [[(row_count,)], None]
        config = config or DucklingBackfillConfig(dry_run=False, skip_ducklake_registration=True)
        s3_glob = export_fn(
            context=MagicMock(),
            client=client,
            config=config,
            target=target,
            settings=settings or {},
            run_id="run1",
            **kwargs,
        )
        calls = [c.args[0] for c in client.execute.call_args_list]
        insert_sql = next(sql for sql in calls if "INSERT INTO FUNCTION" in sql)
        count_sql = next(sql for sql in calls if "count()" in sql)
        return insert_sql, count_sql, s3_glob, client

    def test_events_export_sizes_fanout_to_row_count(self, target):
        # 50M rows at the 5M-row default target → 10 files.
        insert_sql, count_sql, s3_glob, _ = self._run_export(
            export_events_to_duckling_s3, target, row_count=50_000_000, team_id=2, date=datetime(2026, 6, 17)
        )
        assert "PARTITION BY toString(cityHash64(distinct_id) % 10)" in insert_sql
        # Count is filtered to exactly the team-day being exported.
        assert "count()" in count_sql and "team_id = 2 AND toDate(timestamp) = '2026-06-17'" in count_sql
        # The S3 destination carries the {_partition_id} placeholder ClickHouse substitutes per bucket.
        assert "year=2026/month=06/day=17/run1_{_partition_id}.parquet" in insert_sql
        assert s3_glob == "s3://bkt/backfill/events/2/year=2026/month=06/day=17/run1_*.parquet"

    def test_tiny_events_day_is_single_file(self, target):
        insert_sql, _count_sql, _glob, _ = self._run_export(
            export_events_to_duckling_s3, target, row_count=42, team_id=2, date=datetime(2026, 6, 17)
        )
        # A handful of rows collapses to one bucket → one file.
        assert "PARTITION BY toString(cityHash64(distinct_id) % 1)" in insert_sql

    def test_huge_events_day_clamps_to_default_writer_buffer_budget(self, target):
        insert_sql, _count_sql, _glob, client = self._run_export(
            export_events_to_duckling_s3, target, row_count=10_000_000_000, team_id=2, date=datetime(2026, 6, 17)
        )
        assert "PARTITION BY toString(cityHash64(distinct_id) % 64)" in insert_sql

        export_call = next(call for call in client.execute.call_args_list if "INSERT INTO FUNCTION" in call.args[0])
        assert export_call.kwargs["settings"]["output_format_parquet_row_group_size_bytes"] == 512 * 1024 * 1024

    def test_config_can_tune_target_and_max(self, target):
        config = DucklingBackfillConfig(
            dry_run=False, skip_ducklake_registration=True, target_rows_per_file=2_000_000, max_s3_file_fanout=8
        )
        insert_sql, _count_sql, _glob, _ = self._run_export(
            export_events_to_duckling_s3,
            target,
            row_count=10_000_000,
            config=config,
            team_id=2,
            date=datetime(2026, 6, 17),
        )
        # 10M / 2M = 5 files (under the lowered cap of 8).
        assert "PARTITION BY toString(cityHash64(distinct_id) % 5)" in insert_sql

    def test_events_export_applies_configured_row_group_size(self, target):
        row_group_size_bytes = 256 * 1024 * 1024
        config = DucklingBackfillConfig(
            dry_run=False,
            skip_ducklake_registration=True,
            events_parquet_row_group_size_bytes=row_group_size_bytes,
            max_s3_file_fanout=64,
        )

        _insert_sql, _count_sql, _glob, client = self._run_export(
            export_events_to_duckling_s3,
            target,
            row_count=10_000_000,
            config=config,
            settings={"output_format_parquet_row_group_size_bytes": 1},
            team_id=2,
            date=datetime(2026, 6, 17),
        )

        export_call = next(call for call in client.execute.call_args_list if "INSERT INTO FUNCTION" in call.args[0])
        assert export_call.kwargs["settings"]["output_format_parquet_row_group_size_bytes"] == row_group_size_bytes
        assert export_call.kwargs["settings"]["output_format_parquet_row_group_size"] == 250_000

    def test_v2_events_export_checks_source_provenance_before_writing_the_marker(self, target):
        insert_sql, count_sql, _glob, client = self._run_export(
            export_events_to_duckling_s3,
            target,
            row_count=42,
            team_id=2,
            date=datetime(2026, 6, 17),
            columns=EVENTS_COLUMNS_V2,
            uses_source_inserted_at=True,
        )

        assert "    inserted_at,\n" in insert_sql
        assert "    toInt16(1) as _source_inserted_at_version,\n" in insert_sql
        assert "now64(6) as _inserted_at" in insert_sql
        statements = [call.args[0] for call in client.execute.call_args_list]
        assert any("system.tables" in statement for statement in statements)
        assert "system.parts" in insert_sql and "system.parts_columns" in insert_sql
        assert "LEFT JOIN" in insert_sql and "source_part_proof" in insert_sql
        assert "source_events._database" in insert_sql and "source_events._table" in insert_sql
        assert "source_events._part_data_version" in insert_sql
        assert "p.max_time >= toDateTime('2026-06-17 00:00:00')" in insert_sql
        assert "p.min_time < toDateTime('2026-06-18 00:00:00')" in insert_sql
        assert "throwIf(" in insert_sql
        assert EVENTS_SOURCE_INSERTED_AT_PROVENANCE_GUARD_ERROR in insert_sql
        assert "p.database = 'default'" in insert_sql and "p.table = 'events'" in insert_sql
        assert "system.columns" not in insert_sql and "system.columns" not in count_sql
        assert "system.parts" not in count_sql and "throwIf(" not in count_sql

    def test_events_export_automatically_caps_fanout_to_writer_buffer_budget(self, target):
        config = DucklingBackfillConfig(
            events_parquet_row_group_size_bytes=512 * 1024 * 1024,
            max_s3_file_fanout=MAX_S3_FILE_FANOUT,
        )

        insert_sql, _count_sql, _glob, _ = self._run_export(
            export_events_to_duckling_s3,
            target,
            row_count=10_000_000_000,
            config=config,
            team_id=2,
            date=datetime(2026, 6, 17),
        )

        # The 32 GiB nominal staging budget fits at most 64 x 512 MiB writers.
        assert "PARTITION BY toString(cityHash64(distinct_id) % 64)" in insert_sql

    @patch("posthog.dags.events_backfill_to_duckling._resolve_duckling_target")
    def test_events_run_rejects_when_one_writer_exceeds_buffer_budget(self, resolve_target):
        config = DucklingBackfillConfig(
            events_parquet_row_group_size_bytes=32 * 1024 * 1024 * 1024 + 1,
            max_s3_file_fanout=1,
        )
        context = MagicMock(partition_key="2_2026-06-17")

        with pytest.raises(ValueError, match="one events Parquet writer exceeds the 32 GiB"):
            _run_duckling_events_backfill(context, config)

        resolve_target.assert_not_called()

    def test_persons_daily_export_sizes_fanout_and_returns_glob(self, target):
        # 15M rows at the 5M-row default target → 3 files.
        insert_sql, count_sql, s3_glob, client = self._run_export(
            export_persons_to_duckling_s3, target, row_count=15_000_000, team_id=2, date=datetime(2026, 6, 17)
        )
        assert "PARTITION BY toString(cityHash64(distinct_id) % 3)" in insert_sql
        # Pin the full predicate: dropping is_deleted/date would silently over-size the fan-out.
        assert "FROM person WHERE team_id = 2 AND toDate(_timestamp) = '2026-06-17' AND is_deleted = 0" in count_sql
        assert s3_glob == "s3://bkt/backfill/persons/2/year=2026/month=06/run1_*.parquet"

        export_call = next(call for call in client.execute.call_args_list if "INSERT INTO FUNCTION" in call.args[0])
        assert export_call.kwargs["settings"]["output_format_parquet_row_group_size_bytes"] == 128 * 1024 * 1024
        assert export_call.kwargs["settings"]["join_algorithm"] == "grace_hash"
        assert export_call.kwargs["settings"]["max_bytes_in_join"] == 10 * 1024 * 1024 * 1024

    def test_persons_full_export_sizes_fanout_and_returns_glob(self, target):
        # 25M rows at the 5M-row default target → 5 files.
        insert_sql, count_sql, s3_glob, client = self._run_export(
            export_persons_full_to_duckling_s3, target, row_count=25_000_000, team_id=2
        )
        assert "PARTITION BY toString(cityHash64(distinct_id) % 5)" in insert_sql
        assert "FROM person_distinct_id2 WHERE team_id = 2 AND is_deleted = 0" in count_sql
        assert s3_glob == "s3://bkt/backfill/persons/2/year=0/month=0/run1_*.parquet"

        export_call = next(call for call in client.execute.call_args_list if "INSERT INTO FUNCTION" in call.args[0])
        assert export_call.kwargs["settings"]["output_format_parquet_row_group_size_bytes"] == 128 * 1024 * 1024
        assert export_call.kwargs["settings"]["join_algorithm"] == "grace_hash"
        assert export_call.kwargs["settings"]["max_bytes_in_join"] == 10 * 1024 * 1024 * 1024

    @parameterized.expand(
        [
            ("daily", export_persons_to_duckling_s3, {"team_id": 2, "date": datetime(2026, 6, 17)}),
            ("full", export_persons_full_to_duckling_s3, {"team_id": 2}),
        ]
    )
    def test_persons_export_preserves_explicit_join_settings(self, _label, export_fn, kwargs):
        target = DucklingTarget(team_id=2, organization_id="org-1", bucket="bkt", bucket_region="us-east-1")
        _insert_sql, _count_sql, _glob, client = self._run_export(
            export_fn,
            target,
            row_count=1,
            settings={"join_algorithm": "parallel_hash", "max_bytes_in_join": 123},
            **kwargs,
        )

        export_call = next(call for call in client.execute.call_args_list if "INSERT INTO FUNCTION" in call.args[0])
        assert export_call.kwargs["settings"]["join_algorithm"] == "parallel_hash"
        assert export_call.kwargs["settings"]["max_bytes_in_join"] == 123

    @parameterized.expand(
        [
            ("events", export_events_to_duckling_s3, {"team_id": 2, "date": datetime(2026, 6, 17)}),
            ("persons", export_persons_to_duckling_s3, {"team_id": 2, "date": datetime(2026, 6, 17)}),
            ("persons_full", export_persons_full_to_duckling_s3, {"team_id": 2}),
        ]
    )
    def test_dry_run_does_not_touch_clickhouse(self, _label, export_fn, kwargs):
        target = DucklingTarget(team_id=2, organization_id="org-1", bucket="bkt", bucket_region="us-east-1")
        client = MagicMock()
        config = DucklingBackfillConfig(dry_run=True)
        result = export_fn(
            context=MagicMock(), client=client, config=config, target=target, settings={}, run_id="run1", **kwargs
        )
        assert result is None
        # No count, no insert — dry run must not hit the cluster at all.
        client.execute.assert_not_called()


class TestRegisterFilesWithDuckling:
    """Registration must enumerate every file a run produced and register each
    exactly once, while tolerating an empty fan-out."""

    @pytest.fixture
    def target(self):
        return DucklingTarget(team_id=2, organization_id="org-1", bucket="bkt", bucket_region="us-east-1")

    @parameterized.expand(
        [
            ("events", register_files_with_duckling, "events"),
            ("persons", register_persons_files_with_duckling, "persons"),
        ]
    )
    def test_registers_every_globbed_file_once(self, _label, register_fn, table, target=None):
        target = DucklingTarget(team_id=2, organization_id="org-1", bucket="bkt", bucket_region="us-east-1")
        files = [f"s3://bkt/backfill/{table}/2/year=2026/month=06/day=17/run1_{i}.parquet" for i in range(3)]
        conn, _cur = _mock_glob_conn(files)
        config = DucklingBackfillConfig()

        count = register_fn(MagicMock(), target, "s3://bkt/.../run1_*.parquet", config, conn)

        assert count == 3
        # One ducklake_add_data_files CALL per file, exactly once, for exactly these files.
        assert conn.execute.call_count == 3
        calls = _registered_call_strings(conn)
        assert all("ducklake_add_data_files" in c for c in calls)
        # allow_missing => true must be on every CALL — it's what lets the backfill
        # tolerate columns the live ingestion path added to the duckling table via
        # schema evolution but the backfill export doesn't carry.
        assert all("allow_missing => true" in c for c in calls)
        assert all(f"'{path}'" in calls[i] for i, path in enumerate(files))

    @parameterized.expand(
        [
            ("events", register_files_with_duckling),
            ("persons", register_persons_files_with_duckling),
        ]
    )
    def test_empty_glob_registers_nothing(self, _label, register_fn):
        target = DucklingTarget(team_id=2, organization_id="org-1", bucket="bkt", bucket_region="us-east-1")
        conn, _cur = _mock_glob_conn([])
        config = DucklingBackfillConfig()

        count = register_fn(MagicMock(), target, "s3://bkt/.../run1_*.parquet", config, conn)

        assert count == 0
        conn.execute.assert_not_called()

    @parameterized.expand(
        [
            ("skip_registration", {"skip_ducklake_registration": True}),
            ("dry_run", {"dry_run": True}),
        ]
    )
    def test_disabled_paths_register_nothing(self, _label, config_kwargs):
        target = DucklingTarget(team_id=2, organization_id="org-1", bucket="bkt", bucket_region="us-east-1")
        conn, _cur = _mock_glob_conn(["s3://bkt/a/run1_0.parquet"])
        config = DucklingBackfillConfig(**config_kwargs)

        count = register_files_with_duckling(MagicMock(), target, "s3://bkt/.../run1_*.parquet", config, conn)

        assert count == 0
        conn.execute.assert_not_called()  # never even globs

    def test_glob_run_files_uses_parameterized_glob(self, target):
        conn, cur = _mock_glob_conn(["s3://bkt/x/run1_0.parquet", "s3://bkt/x/run1_1.parquet"])

        files = _glob_run_files(conn, "s3://bkt/x/run1_*.parquet")

        assert files == ["s3://bkt/x/run1_0.parquet", "s3://bkt/x/run1_1.parquet"]
        sql, params = cur.execute.call_args.args
        assert "glob(%s)" in sql
        assert params == ("s3://bkt/x/run1_*.parquet",)

    def test_glob_run_files_empty_day_returns_no_files(self):
        # A zero-event team-day writes no Parquet, so the glob matches nothing and
        # duckgres returns a command-complete with no result set: fetchall() raises
        # "the last operation didn't produce a result". _glob_run_files must absorb
        # that and return [] (nothing to register).
        conn = MagicMock()
        cur = MagicMock()
        cur.fetchall.side_effect = psycopg.ProgrammingError("the last operation didn't produce a result")
        conn.cursor.return_value.__enter__.return_value = cur
        conn.cursor.return_value.__exit__.return_value = False

        assert _glob_run_files(conn, "s3://bkt/x/run1_*.parquet") == []

    def test_glob_run_files_propagates_other_programming_errors(self):
        # A genuine SQL error must not be swallowed as "no files".
        conn = MagicMock()
        cur = MagicMock()
        cur.fetchall.side_effect = psycopg.ProgrammingError("syntax error at or near")
        conn.cursor.return_value.__enter__.return_value = cur
        conn.cursor.return_value.__exit__.return_value = False

        with pytest.raises(psycopg.ProgrammingError, match="syntax error"):
            _glob_run_files(conn, "s3://bkt/x/run1_*.parquet")


_EVENTS_SPEC_ROWS = [(0, "year"), (1, "month"), (2, "day")]
_PERSONS_SPEC_ROWS = [(0, "year"), (1, "month")]


def _make_catalog_conn_mock(
    *,
    post_condition_row: tuple[int, int, int],
    spec_rows: list[tuple[int, str]] | None = None,
    partition_info_rows: list[tuple[int, int]] | None = None,
    lock_acquired: bool = True,
):
    """Builds a MagicMock catalog conn + cur that returns scripted values for the
    sequence of fetches _fixup_partition_values_for_added_files makes. Order:
      fetchone() → advisory lock result
      fetchall() → partition_info_rows
      fetchall() → spec_rows (live partition_column spec)
      fetchone() → post_condition_row

    post_condition_row is required: defaulting it to (0, 0, 0) would silently
    trip the post-condition's `total != len(file_paths)` branch in any test
    that passes a non-empty file list — a footgun for future tests.
    """
    cur = MagicMock()
    cur.fetchone.side_effect = [(lock_acquired,), post_condition_row]
    cur.fetchall.side_effect = [
        partition_info_rows or [(760, 761)],
        spec_rows or _EVENTS_SPEC_ROWS,
    ]
    cur.__enter__.return_value = cur
    cur.__exit__.return_value = None

    conn = MagicMock()
    conn.cursor.return_value = cur
    conn.__enter__.return_value = conn
    conn.__exit__.return_value = None
    # `closed` defaults to a truthy MagicMock; explicitly False so the finally
    # block's `if not conn.closed` guard runs the unlock path.
    conn.closed = False
    return conn, cur


class TestDucklakeFilePartitionValueFixupFlag:
    @parameterized.expand(
        [
            ("unset", None, True),
            ("true", "true", True),
            ("True_mixedcase", "True", True),
            ("one", "1", True),
            ("yes", "yes", True),
            ("on", "on", True),
            ("false", "false", False),
            ("zero", "0", False),
            ("no", "no", False),
            ("garbage", "garbage", False),
            ("empty", "", False),
        ]
    )
    def test_flag_parsing(self, _label, env_value, expected):
        original = os.environ.get(_DUCKLAKE_FILE_PARTITION_VALUE_FIXUP_ENV_VAR)
        if env_value is None:
            os.environ.pop(_DUCKLAKE_FILE_PARTITION_VALUE_FIXUP_ENV_VAR, None)
        else:
            os.environ[_DUCKLAKE_FILE_PARTITION_VALUE_FIXUP_ENV_VAR] = env_value
        try:
            assert _ducklake_file_partition_value_fixup_enabled() is expected
        finally:
            if original is None:
                os.environ.pop(_DUCKLAKE_FILE_PARTITION_VALUE_FIXUP_ENV_VAR, None)
            else:
                os.environ[_DUCKLAKE_FILE_PARTITION_VALUE_FIXUP_ENV_VAR] = original


class TestDucklakeFilePartitionValueFixupHelper:
    @pytest.fixture
    def target(self):
        return DucklingTarget(team_id=2, organization_id="org-1", bucket="bkt", bucket_region="us-east-1")

    @patch("posthog.dags.events_backfill_to_duckling._open_catalog_conn")
    def test_empty_file_list_is_noop(self, mock_open_conn, target):
        _fixup_partition_values_for_added_files(MagicMock(), target, "events", "events", [])
        mock_open_conn.assert_not_called()

    @patch("posthog.dags.events_backfill_to_duckling._open_catalog_conn")
    def test_unknown_table_kind_raises(self, mock_open_conn, target):
        # table_kind is Literal["events", "persons"] so a bad value triggers a
        # mypy error too; the type: ignore is the test-only way to exercise the
        # runtime guard. The runtime guard exists as belt-and-suspenders for
        # any caller that bypasses static typing.
        with pytest.raises(ValueError, match="_DUCKLAKE_FILE_PARTITION_VALUE_SPEC has no entry"):
            _fixup_partition_values_for_added_files(
                MagicMock(),
                target,
                "unknown_kind",  # type: ignore[arg-type]
                "unknown_table",
                ["s3://bkt/whatever/year=2026/month=06/day=17/run1.parquet"],
            )
        mock_open_conn.assert_not_called()

    @parameterized.expand(
        [
            ("missing_year", "events", "s3://bkt/backfill/events/2/month=06/day=17/run1.parquet"),
            ("missing_day_events", "events", "s3://bkt/backfill/events/2/year=2026/month=06/run1.parquet"),
            ("missing_month_persons", "persons", "s3://bkt/backfill/persons/2/year=2026/run1.parquet"),
            ("nonparquet_suffix", "events", "s3://bkt/backfill/events/2/year=2026/month=06/day=17/run1.txt"),
            ("lake_relative", "events", "ducklake-abcdef.parquet"),
        ]
    )
    @patch("posthog.dags.events_backfill_to_duckling._open_catalog_conn")
    def test_pre_flight_rejects_malformed_paths(self, _label, kind, bad_path, mock_open_conn):
        target = DucklingTarget(team_id=2, organization_id="org-1", bucket="bkt", bucket_region="us-east-1")
        with pytest.raises(ValueError, match="do not match the expected hive layout"):
            _fixup_partition_values_for_added_files(MagicMock(), target, kind, kind, [bad_path])
        mock_open_conn.assert_not_called()

    @patch("posthog.dags.events_backfill_to_duckling._open_catalog_conn")
    def test_persons_full_export_path_accepted(self, mock_open_conn, target):
        # Persons "full" export writes year=0/month=0; the regex must accept it.
        # We let _open_catalog_conn raise so the test asserts regex-passed-but-then-stopped.
        mock_open_conn.side_effect = RuntimeError("regex passed")
        with pytest.raises(RuntimeError, match="regex passed"):
            _fixup_partition_values_for_added_files(
                MagicMock(),
                target,
                "persons",
                "persons",
                ["s3://bkt/backfill/persons/2/year=0/month=0/run1_0.parquet"],
            )
        mock_open_conn.assert_called_once_with(target)

    @parameterized.expand(
        [
            ("events_suffixed", "events", "events_acme"),
            ("persons_suffixed", "persons", "persons_acme"),
        ]
    )
    @patch("posthog.dags.events_backfill_to_duckling._open_catalog_conn")
    def test_suffixed_table_name_uses_actual_name_in_catalog_lookup(
        self, _label, kind, actual_table_name, mock_open_conn
    ):
        # When the team's CP row names suffixed tables, the dagster registration
        # path writes to events_<suffix> / persons_<suffix>. The fix-up must
        # look up THAT table in the catalog, not the bare kind name. Verified
        # by inspecting the cur.execute call binding the table_name param.
        target = DucklingTarget(team_id=2, organization_id="org-1", bucket="bkt", bucket_region="us-east-1")
        ext = "/day=17/run1_0.parquet" if kind == "events" else "/run1_0.parquet"
        files = [f"s3://bkt/backfill/{kind}/2/year=2026/month=06{ext}"]
        spec_rows = _EVENTS_SPEC_ROWS if kind == "events" else _PERSONS_SPEC_ROWS
        conn, cur = _make_catalog_conn_mock(post_condition_row=(0, 0, len(files)), spec_rows=spec_rows)
        mock_open_conn.return_value = conn

        _fixup_partition_values_for_added_files(MagicMock(), target, kind, actual_table_name, files)

        # The partition_info SELECT is parameter-bound with (table_name,); pin
        # that we're querying for the suffixed name, not the bare kind.
        partition_info_calls = [c for c in cur.execute.call_args_list if "ducklake_partition_info" in str(c.args[0])]
        assert len(partition_info_calls) == 1
        assert partition_info_calls[0].args[1] == (actual_table_name,)


class TestDucklakeFilePartitionValueFixupCatalogInteraction:
    @pytest.fixture
    def target(self):
        return DucklingTarget(team_id=2, organization_id="org-1", bucket="bkt", bucket_region="us-east-1")

    @patch("posthog.dags.events_backfill_to_duckling._open_catalog_conn")
    def test_session_bounded_and_lock_taken_before_any_dml(self, mock_open_conn, target):
        files = ["s3://bkt/backfill/events/2/year=2026/month=06/day=17/run1_0.parquet"]
        conn, cur = _make_catalog_conn_mock(post_condition_row=(0, 0, len(files)))
        mock_open_conn.return_value = conn

        _fixup_partition_values_for_added_files(MagicMock(), target, "events", "events", files)

        executed_sql = [str(call.args[0]) for call in cur.execute.call_args_list]
        # Session advisory lock is acquired OUTSIDE the txn (the very first SQL)
        # so retry backoffs don't sit idle-in-transaction. SET LOCAL bounds come
        # immediately after, inside the txn, before any DML.
        assert "pg_try_advisory_lock" in executed_sql[0]
        assert "SET LOCAL statement_timeout" in executed_sql[1]
        assert "SET LOCAL lock_timeout" in executed_sql[2]
        # Nothing touches the file_partition_value table before the lock is held.
        assert not any("file_partition_value" in s for s in executed_sql[:3])
        # Lock is released at the end (best-effort, via finally).
        assert "pg_advisory_unlock" in executed_sql[-1]

    @patch("posthog.dags.events_backfill_to_duckling._open_catalog_conn")
    def test_runtime_spec_mismatch_raises(self, mock_open_conn, target):
        files = ["s3://bkt/backfill/events/2/year=2026/month=06/day=17/run1_0.parquet"]
        # Live catalog returns only (year, month) for an events table that expects
        # (year, month, day) — the fix-up must fail before any DML.
        # post_condition_row never reached (spec mismatch raises earlier); pass a dummy.
        conn, cur = _make_catalog_conn_mock(spec_rows=[(0, "year"), (1, "month")], post_condition_row=(0, 0, 0))
        mock_open_conn.return_value = conn

        with pytest.raises(RuntimeError, match="live catalog spec for posthog.events"):
            _fixup_partition_values_for_added_files(MagicMock(), target, "events", "events", files)

        executed_sql = [str(call.args[0]) for call in cur.execute.call_args_list]
        assert not any("DELETE FROM" in s for s in executed_sql)
        assert not any("INSERT INTO" in s for s in executed_sql)

    @patch("posthog.dags.events_backfill_to_duckling._open_catalog_conn")
    def test_post_condition_failure_raises(self, mock_open_conn, target):
        files = ["s3://bkt/backfill/events/2/year=2026/month=06/day=17/run1_0.parquet"]
        # Post-condition returns 1 wrong-indexes row → must raise.
        conn, _cur = _make_catalog_conn_mock(post_condition_row=(1, 0, 1))
        mock_open_conn.return_value = conn

        with pytest.raises(RuntimeError, match="post-condition failed"):
            _fixup_partition_values_for_added_files(MagicMock(), target, "events", "events", files)

    @patch("posthog.dags.events_backfill_to_duckling._open_catalog_conn")
    def test_unique_partition_info_required(self, mock_open_conn, target):
        files = ["s3://bkt/backfill/events/2/year=2026/month=06/day=17/run1_0.parquet"]
        # Two live partition_info rows for the same table → ambiguous → fail loud.
        # post_condition_row never reached (partition_info-cardinality check raises earlier).
        conn, _cur = _make_catalog_conn_mock(partition_info_rows=[(760, 761), (760, 999)], post_condition_row=(0, 0, 0))
        mock_open_conn.return_value = conn

        with pytest.raises(RuntimeError, match="expected exactly one live partition_info"):
            _fixup_partition_values_for_added_files(MagicMock(), target, "events", "events", files)

    @patch("posthog.dags.events_backfill_to_duckling.time.sleep", lambda _: None)
    @patch("posthog.dags.events_backfill_to_duckling._open_catalog_conn")
    def test_advisory_lock_exhaustion_raises(self, mock_open_conn, target):
        files = ["s3://bkt/backfill/events/2/year=2026/month=06/day=17/run1_0.parquet"]
        # Lock acquisition never succeeds within the retry budget.
        cur = MagicMock()
        cur.fetchone.side_effect = [(False,)] * 100  # plenty for the retry loop
        cur.__enter__.return_value = cur
        cur.__exit__.return_value = None
        conn = MagicMock()
        conn.cursor.return_value = cur
        conn.__enter__.return_value = conn
        conn.__exit__.return_value = None
        mock_open_conn.return_value = conn

        with pytest.raises(RuntimeError, match="could not acquire .* advisory lock"):
            _fixup_partition_values_for_added_files(MagicMock(), target, "events", "events", files)


class TestRegisterTriggersFixup:
    @parameterized.expand(
        [
            ("events", register_files_with_duckling, "events"),
            ("persons", register_persons_files_with_duckling, "persons"),
        ]
    )
    @patch("posthog.dags.events_backfill_to_duckling._fixup_partition_values_for_added_files")
    @patch("posthog.dags.events_backfill_to_duckling._ducklake_file_partition_value_fixup_enabled", return_value=True)
    def test_fixup_called_with_registered_paths_when_enabled(
        self, _label, register_fn, kind, _mock_enabled, mock_fixup
    ):
        target = DucklingTarget(team_id=2, organization_id="org-1", bucket="bkt", bucket_region="us-east-1")
        files = [f"s3://bkt/backfill/{kind}/2/year=2026/month=06/day=17/run1_{i}.parquet" for i in range(3)]
        conn, _cur = _mock_glob_conn(files)
        config = DucklingBackfillConfig()

        register_fn(MagicMock(), target, "s3://bkt/.../run1_*.parquet", config, conn)

        assert mock_fixup.call_count == 1
        # Positional signature: (context, target, table_kind, table_name, file_paths).
        # Pin the non-context args; context is a MagicMock so we don't compare it.
        passed_target, passed_kind, passed_table_name, passed_files = mock_fixup.call_args.args[1:]
        assert passed_target == target
        assert passed_kind == kind
        # Unsuffixed: actual table name equals the kind (target defaults events_table="events").
        assert passed_table_name == kind
        assert passed_files == files

    @parameterized.expand(
        [
            (
                "events_suffixed",
                register_files_with_duckling,
                "events",
                "events_acme",
                {"events_table": "events_acme"},
            ),
            (
                "persons_suffixed",
                register_persons_files_with_duckling,
                "persons",
                "persons_acme",
                {"persons_table": "persons_acme"},
            ),
        ]
    )
    @patch("posthog.dags.events_backfill_to_duckling._fixup_partition_values_for_added_files")
    @patch("posthog.dags.events_backfill_to_duckling._ducklake_file_partition_value_fixup_enabled", return_value=True)
    def test_fixup_passes_suffixed_table_name(
        self, _label, register_fn, kind, expected_table_name, target_overrides, _mock_enabled, mock_fixup
    ):
        # When the team's CP row names suffixed tables, target.{events,persons}_table
        # carries the suffixed name. The fix-up trigger must pass that actual
        # name through so the catalog lookup targets the right table.
        target = DucklingTarget(
            team_id=2,
            organization_id="org-1",
            bucket="bkt",
            bucket_region="us-east-1",
            **target_overrides,
        )
        files = [f"s3://bkt/backfill/{kind}/2/year=2026/month=06/day=17/run1_0.parquet"]
        conn, _cur = _mock_glob_conn(files)
        config = DucklingBackfillConfig()

        register_fn(MagicMock(), target, "s3://bkt/.../run1_*.parquet", config, conn)

        passed_kind, passed_table_name = mock_fixup.call_args.args[2:4]
        assert passed_kind == kind
        assert passed_table_name == expected_table_name

    @parameterized.expand(
        [
            ("events", register_files_with_duckling),
            ("persons", register_persons_files_with_duckling),
        ]
    )
    @patch("posthog.dags.events_backfill_to_duckling._fixup_partition_values_for_added_files")
    @patch("posthog.dags.events_backfill_to_duckling._ducklake_file_partition_value_fixup_enabled", return_value=False)
    def test_fixup_skipped_when_flag_disabled(self, _label, register_fn, _mock_enabled, mock_fixup):
        target = DucklingTarget(team_id=2, organization_id="org-1", bucket="bkt", bucket_region="us-east-1")
        files = ["s3://bkt/backfill/events/2/year=2026/month=06/day=17/run1_0.parquet"]
        conn, _cur = _mock_glob_conn(files)
        config = DucklingBackfillConfig()

        register_fn(MagicMock(), target, "s3://bkt/.../run1_*.parquet", config, conn)

        mock_fixup.assert_not_called()

    @parameterized.expand(
        [
            ("events", register_files_with_duckling),
            ("persons", register_persons_files_with_duckling),
        ]
    )
    @patch("posthog.dags.events_backfill_to_duckling._fixup_partition_values_for_added_files")
    @patch("posthog.dags.events_backfill_to_duckling._ducklake_file_partition_value_fixup_enabled", return_value=True)
    def test_fixup_skipped_when_no_files_registered(self, _label, register_fn, _mock_enabled, mock_fixup):
        # Empty glob → no ducklake_add_data_files calls → no fixup either.
        target = DucklingTarget(team_id=2, organization_id="org-1", bucket="bkt", bucket_region="us-east-1")
        conn, _cur = _mock_glob_conn([])
        config = DucklingBackfillConfig()

        register_fn(MagicMock(), target, "s3://bkt/.../run1_*.parquet", config, conn)

        mock_fixup.assert_not_called()


# Column SELECT used to synthesize events Parquet files for the round-trip test.
def _events_rows_select(n_rows, uuid_prefix, ts, *, source_inserted_at=None):
    source_columns = (
        f",\n            {source_inserted_at} AS inserted_at,\n            1::SMALLINT AS _source_inserted_at_version"
        if source_inserted_at is not None
        else ""
    )
    return f"""
        SELECT
            ('{uuid_prefix}-' || i)::VARCHAR AS uuid,
            '$pageview'::VARCHAR AS event,
            '{{}}'::VARCHAR AS properties,
            '{ts}'::TIMESTAMPTZ AS timestamp,
            2::BIGINT AS team_id,
            2::BIGINT AS project_id,
            ('user-' || i)::VARCHAR AS distinct_id,
            ''::VARCHAR AS elements_chain,
            '{ts}'::TIMESTAMPTZ AS created_at,
            ('person-' || i)::VARCHAR AS person_id,
            '{ts}'::TIMESTAMPTZ AS person_created_at,
            '{{}}'::VARCHAR AS person_properties,
            '{{}}'::VARCHAR AS group0_properties,
            '{{}}'::VARCHAR AS group1_properties,
            '{{}}'::VARCHAR AS group2_properties,
            '{{}}'::VARCHAR AS group3_properties,
            '{{}}'::VARCHAR AS group4_properties,
            '{ts}'::TIMESTAMPTZ AS group0_created_at,
            '{ts}'::TIMESTAMPTZ AS group1_created_at,
            '{ts}'::TIMESTAMPTZ AS group2_created_at,
            '{ts}'::TIMESTAMPTZ AS group3_created_at,
            '{ts}'::TIMESTAMPTZ AS group4_created_at,
            'full'::VARCHAR AS person_mode,
            false::BOOLEAN AS historical_migration{source_columns},
            '{ts}'::TIMESTAMPTZ AS _inserted_at
        FROM range({n_rows}) AS t(i)
    """


class _DuckdbPsycopgAdapter:
    """Adapts a raw duckdb connection to the slice of the psycopg API the production
    duckgres helpers use (`conn.cursor()` context manager, `cur.execute(sql, params)`,
    `cur.fetchall()`, `cur.rowcount`, and `conn.execute(psql.Composed)`), so the REAL
    register_files_with_duckling / _glob_run_files / delete_events_partition_data run
    against a local DuckLake catalog instead of being re-implemented in the test."""

    def __init__(self, duck: Any):
        self._duck = duck
        self._result: Any = None

    # The production code uses one connection as both connection and cursor; in this
    # single-threaded test we can be both.
    def cursor(self):
        return self

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    @contextmanager
    def transaction(self):
        self._duck.execute("BEGIN TRANSACTION")
        try:
            yield
        except BaseException:
            self._duck.execute("ROLLBACK")
            raise
        else:
            self._duck.execute("COMMIT")

    def execute(self, query, params=None):
        # register_*_files passes a psql.Composed (render it); _glob_run_files /
        # delete_* pass a %s-parameterized string (translate to duckdb's ? binding).
        sql = query.as_string() if hasattr(query, "as_string") else query.replace("%s", "?")
        try:
            self._result = self._duck.execute(sql, list(params)) if params else self._duck.execute(sql)
        except duckdb.CatalogException as exc:
            if sql.lstrip().upper().startswith("DESCRIBE") and "does not exist" in str(exc):
                raise psycopg.errors.UndefinedTable(str(exc)) from exc
            raise
        return self

    def fetchall(self):
        return self._result.fetchall()

    @property
    def rowcount(self):
        return -1  # production treats -1 as unknown → 0; the test asserts via SELECT count(*)


class TestFannedOutLayoutRoundTrip:
    """End-to-end against a real DuckLake catalog, driving the PRODUCTION registration and
    delete helpers (via _DuckdbPsycopgAdapter): a fanned-out team-day registers as many
    files whose rows all become queryable, and a re-run with a different fan-out re-registers
    cleanly via DELETE-before-register without duplicating or counting orphans."""

    @pytest.fixture
    def lake(self, tmp_path):
        catalog_path = str(tmp_path / "test.ducklake")
        data_path = str(tmp_path / "data")
        os.makedirs(data_path)

        conn = duckdb.connect()
        conn.execute("INSTALL ducklake")
        conn.execute("LOAD ducklake")
        # Attach under the production alias so register_files_with_duckling (which uses
        # DUCKLAKE_ALIAS internally) targets this catalog.
        conn.execute(f"ATTACH 'ducklake:{catalog_path}' AS {DUCKLAKE_ALIAS} (DATA_PATH '{data_path}')")
        conn.execute(f"CREATE SCHEMA IF NOT EXISTS {DUCKLAKE_ALIAS}.posthog")
        conn.execute(EVENTS_TABLE_DDL.format(catalog=DUCKLAKE_ALIAS, table="events"))
        conn.execute(
            f"ALTER TABLE {DUCKLAKE_ALIAS}.posthog.events "
            "SET PARTITIONED BY (year(timestamp), month(timestamp), day(timestamp))"
        )
        yield conn, str(tmp_path)
        conn.close()

    def _write_fanned_out_day(self, conn, root, run_id, n_files, rows_per_file):
        """Write n_files Parquet files into the day= dir, mirroring PARTITION BY output."""
        day_dir = os.path.join(root, "events", "2", "year=2026", "month=06", "day=17")
        os.makedirs(day_dir, exist_ok=True)
        for bucket in range(n_files):
            path = os.path.join(day_dir, f"{run_id}_{bucket}.parquet")
            conn.execute(
                f"COPY ({_events_rows_select(rows_per_file, f'{run_id}-{bucket}', '2026-06-17 12:00:00+00')}) "
                f"TO '{path}' (FORMAT PARQUET)"
            )
        return os.path.join(day_dir, f"{run_id}_*.parquet")

    def _count(self, conn):
        return conn.execute(f"SELECT count(*) FROM {DUCKLAKE_ALIAS}.posthog.events").fetchone()[0]

    def _register(self, conn, file_glob):
        """Drive the PRODUCTION register_files_with_duckling against the real catalog."""
        target = DucklingTarget(team_id=2, organization_id="org-1", bucket="bkt", bucket_region="us-east-1")
        config = DucklingBackfillConfig()
        # The adapter duck-types the psycopg.Connection slice these helpers use.
        adapter = cast("psycopg.Connection[Any]", _DuckdbPsycopgAdapter(conn))
        return register_files_with_duckling(MagicMock(), target, file_glob, config, adapter)

    def _delete_day(self, conn):
        """Drive the PRODUCTION ranged DELETE against the real catalog."""
        target = DucklingTarget(team_id=2, organization_id="org-1", bucket="bkt", bucket_region="us-east-1")
        adapter = cast("psycopg.Connection[Any]", _DuckdbPsycopgAdapter(conn))
        delete_events_partition_data(MagicMock(), target, 2, datetime(2026, 6, 17), conn=adapter)

    def test_many_files_register_and_all_rows_queryable(self, lake):
        conn, root = lake
        file_glob = self._write_fanned_out_day(conn, root, "run1", n_files=4, rows_per_file=10)

        registered = self._register(conn, file_glob)

        assert registered == 4  # one INSERT produced many files, all registered exactly once
        assert self._count(conn) == 40

    def test_rerun_does_not_duplicate_or_count_orphans(self, lake):
        conn, root = lake

        # First run: 4 files, 40 rows.
        glob1 = self._write_fanned_out_day(conn, root, "run1", n_files=4, rows_per_file=10)
        self._delete_day(conn)
        assert self._register(conn, glob1) == 4
        assert self._count(conn) == 40

        # Re-run with a NEW run_id AND a different fan-out (3 vs 4) writes a fresh file set.
        # The prior run's files stay on disk as orphans (different run_id prefix).
        glob2 = self._write_fanned_out_day(conn, root, "run2", n_files=3, rows_per_file=10)

        # DELETE-before-register clears the day's catalog rows, then we register only
        # this run's files (run-scoped glob never sees run1's orphans).
        self._delete_day(conn)
        assert self._register(conn, glob2) == 3

        # Exactly the re-run's rows — no duplication, orphaned run1 files not counted.
        assert self._count(conn) == 30

    def test_allow_missing_handles_schema_evolution(self, lake):
        """When the duckling table has a column the backfill export doesn't (schema
        evolution from the live ingestion path), allow_missing => true lets
        registration succeed with NULL fill. Without the flag, the same file is
        rejected — proving the flag is load-bearing, not decorative."""
        conn, root = lake

        # Simulate the live ingestion path adding a column the backfill doesn't export.
        conn.execute(f"ALTER TABLE {DUCKLAKE_ALIAS}.posthog.events ADD COLUMN captured_at TIMESTAMPTZ")

        # Write a fanned-out day WITHOUT captured_at — exactly what the backfill exports.
        file_glob = self._write_fanned_out_day(conn, root, "run1", n_files=1, rows_per_file=5)
        single_file = file_glob.replace("_*.parquet", "_0.parquet")

        # Negative control: without allow_missing, the same file is rejected with the
        # same class of error that broke the prod backfill.
        with pytest.raises(duckdb.Error, match="captured_at"):
            conn.execute(
                f"CALL ducklake_add_data_files('{DUCKLAKE_ALIAS}', 'events', '{single_file}', schema => 'posthog')"
            )

        # The fix: register_files_with_duckling passes allow_missing => true.
        self._delete_day(conn)
        assert self._register(conn, file_glob) == 1
        assert self._count(conn) == 5

        # The missing column is NULL-filled for every backfilled row.
        cap_vals = [r[0] for r in conn.execute(f"SELECT captured_at FROM {DUCKLAKE_ALIAS}.posthog.events").fetchall()]
        assert cap_vals == [None] * 5

    def test_v2_marker_distinguishes_source_null_from_old_file_missing_field(self, tmp_path):
        catalog_path = str(tmp_path / "test.ducklake")
        data_path = str(tmp_path / "data")
        os.makedirs(data_path)
        conn = duckdb.connect()
        conn.execute("INSTALL ducklake")
        conn.execute("LOAD ducklake")
        conn.execute(f"ATTACH 'ducklake:{catalog_path}' AS {DUCKLAKE_ALIAS} (DATA_PATH '{data_path}')")
        conn.execute(f"CREATE SCHEMA IF NOT EXISTS {DUCKLAKE_ALIAS}.posthog")
        conn.execute(EVENTS_TABLE_DDL_V2.format(catalog=DUCKLAKE_ALIAS, table="events"))
        conn.execute(
            f"ALTER TABLE {DUCKLAKE_ALIAS}.posthog.events "
            "SET PARTITIONED BY (year(timestamp), month(timestamp), day(timestamp))"
        )
        conn.execute("SET TimeZone = 'UTC'")
        day_dir = os.path.join(str(tmp_path), "events", "2", "year=2026", "month=06", "day=17")
        os.makedirs(day_dir)
        old_path = os.path.join(day_dir, "run1_0.parquet")
        v2_path = os.path.join(day_dir, "run1_1.parquet")
        conn.execute(
            f"COPY ({_events_rows_select(2, 'old', '2026-06-17 12:00:00+00')}) TO '{old_path}' (FORMAT PARQUET)"
        )
        source_inserted_at = (
            "CASE WHEN i = 0 THEN NULL::TIMESTAMPTZ ELSE '2026-06-17 12:34:56.123456+00'::TIMESTAMPTZ END"
        )
        conn.execute(
            f"COPY ({_events_rows_select(2, 'new', '2026-06-17 12:00:00+00', source_inserted_at=source_inserted_at)}) "
            f"TO '{v2_path}' (FORMAT PARQUET)"
        )
        target = DucklingTarget(team_id=2, organization_id="org-1", bucket="bkt", bucket_region="us-east-1")
        adapter = cast("psycopg.Connection[Any]", _DuckdbPsycopgAdapter(conn))

        registered = register_files_with_duckling(
            MagicMock(), target, os.path.join(day_dir, "run1_*.parquet"), DucklingBackfillConfig(), adapter
        )

        assert registered == 2
        rows = {
            row[0]: row[1:]
            for row in conn.execute(
                f"SELECT uuid, inserted_at, _source_inserted_at_version, _inserted_at "
                f"FROM {DUCKLAKE_ALIAS}.posthog.events"
            ).fetchall()
        }
        assert all(rows[f"old-{i}"][:2] == (None, None) for i in range(2))
        assert rows["new-0"][0] is None and rows["new-0"][1] == 1
        assert rows["new-1"][0] == datetime(2026, 6, 17, 12, 34, 56, 123456, tzinfo=UTC)
        assert rows["new-1"][1] == 1
        assert rows["new-1"][2] == datetime(2026, 6, 17, 12, 0, tzinfo=UTC)
        eligible = conn.execute(
            f"SELECT uuid FROM {DUCKLAKE_ALIAS}.posthog.events WHERE _source_inserted_at_version = 1 ORDER BY uuid"
        ).fetchall()
        assert eligible == [("new-0",), ("new-1",)]
        conn.close()

    def test_transactional_replacement_keeps_the_old_day_on_failure(self, lake):
        conn, root = lake
        old_glob = self._write_fanned_out_day(conn, root, "run1", n_files=1, rows_per_file=3)
        assert self._register(conn, old_glob) == 1
        target = DucklingTarget(team_id=2, organization_id="org-1", bucket="bkt", bucket_region="us-east-1")
        adapter = cast("psycopg.Connection[Any]", _DuckdbPsycopgAdapter(conn))
        day_dir = os.path.join(root, "events", "2", "year=2026", "month=06", "day=17")
        bad_path = os.path.join(day_dir, "bad_0.parquet")
        with open(bad_path, "wb") as file:
            file.write(b"not parquet")

        def delete_day() -> None:
            delete_events_partition_data(MagicMock(), target, 2, datetime(2026, 6, 17), conn=adapter)

        with pytest.raises(duckdb.Error):
            register_files_with_duckling(
                MagicMock(),
                target,
                os.path.join(day_dir, "bad_*.parquet"),
                DucklingBackfillConfig(),
                adapter,
                before_register=delete_day,
                transaction=True,
            )

        assert self._count(conn) == 3

        new_glob = self._write_fanned_out_day(conn, root, "run2", n_files=2, rows_per_file=2)
        assert (
            register_files_with_duckling(
                MagicMock(),
                target,
                new_glob,
                DucklingBackfillConfig(),
                adapter,
                before_register=delete_day,
                transaction=True,
            )
            == 2
        )
        assert self._count(conn) == 4


class _FakeTrinoBackfillCatalog:
    def __init__(
        self,
        layout_mismatch: bool = False,
        max_files: int = 2_000,
        upgraded: bool = False,
        table_columns: dict[str, tuple[str, bool]] | None = None,
    ) -> None:
        self.layout_mismatch = layout_mismatch
        self.max_files = max_files
        self.upgraded = upgraded
        self.table_columns = dict(table_columns or {})
        self.rebuilt = False
        self.calls: list[tuple[Any, ...]] = []
        self.tables: list[tuple[str, dict[str, str]]] = []
        self.required_nullable_columns: list[tuple[str, frozenset[str]]] = []
        self.column_checks: list[tuple[str, frozenset[str]]] = []
        self.registered: list[tuple[str, list[str], str, DuckLakeDayReplacement | DuckLakeTableReplacement | None]] = []
        self.deleted: list[tuple[str, DuckLakeDayReplacement | DuckLakeTableReplacement]] = []
        self.connection_open = False
        self.exports_at_connect = 0
        self.count_exports: Callable[[], int] = lambda: 0

    @contextmanager
    def connect(self, *_args: Any, **_kwargs: Any) -> Iterator["_FakeTrinoBackfillCatalog"]:
        self.connection_open = True
        self.exports_at_connect = self.count_exports()
        try:
            yield self
        finally:
            self.connection_open = False

    def _require_live_connection(self) -> None:
        assert self.connection_open, "a statement ran without an open Trino connection"
        assert self.count_exports() == self.exports_at_connect, (
            "a Trino connection stayed open across an export, so its credential lapsed"
        )

    def ensure_table(
        self,
        table: str,
        columns: dict[str, str],
        *,
        drop_first: bool,
        create_if_missing: bool,
        validate: bool,
        required_nullable_columns: Collection[str] = (),
        before_drop: Callable[[], None] | None = None,
    ) -> None:
        self._require_live_connection()
        if self.layout_mismatch and validate and not self.rebuilt:
            raise DuckLakeTableLayoutError("the table has unsigned columns")
        self.tables.append((table, dict(columns)))
        self.required_nullable_columns.append((table, frozenset(required_nullable_columns)))
        if drop_first:
            if before_drop is not None:
                before_drop()
            self.table_columns.clear()
        if create_if_missing and not self.table_columns:
            nullable = set(required_nullable_columns)
            self.table_columns = {name: (data_type, name in nullable) for name, data_type in columns.items()}

    def column_metadata(self, table: str) -> dict[str, tuple[str, bool]]:
        self._require_live_connection()
        if self.table_columns:
            return dict(self.table_columns)
        if self.upgraded:
            return {
                column: (EVENTS_TRINO_COLUMN_TYPES_V2[column], True)
                for column in EVENTS_SOURCE_INSERTED_AT_REQUIRED_COLUMNS
            }
        return {}

    def present_columns(self, table: str, columns: Collection[str]) -> set[str]:
        self._require_live_connection()
        self.column_checks.append((table, frozenset(columns)))
        if self.upgraded:
            return set(columns)
        return set(columns) & set(self.column_metadata(table))

    def replace_table(
        self,
        table: str,
        columns: dict[str, str],
        *,
        before_replace: Callable[[], None] | None = None,
    ) -> None:
        self._require_live_connection()
        if before_replace is not None:
            before_replace()
        self.calls.append(("replace", table))
        self.rebuilt = True

    def validate_file_count(self, files: list[str]) -> None:
        if len(files) > self.max_files:
            raise ValueError(f"The export wrote {len(files)} files, more than {self.max_files}")

    def register_files(
        self,
        table: str,
        files: list[str],
        *,
        import_id: str,
        replacement: DuckLakeDayReplacement | DuckLakeTableReplacement | None,
        before_replace: Callable[[], None] | None = None,
    ) -> int:
        self._require_live_connection()
        if before_replace is not None:
            before_replace()
        self.calls.append(("register", table, replacement))
        self.registered.append((table, list(files), import_id, replacement))
        return len(files)

    def delete_rows(
        self,
        table: str,
        replacement: DuckLakeDayReplacement | DuckLakeTableReplacement,
        *,
        before_replace: Callable[[], None] | None = None,
    ) -> None:
        self._require_live_connection()
        if before_replace is not None:
            before_replace()
        self.deleted.append((table, replacement))


class _FakeExportClickHouse:
    def __init__(
        self,
        files_per_export: int,
        days: list[tuple[date, int]] | None = None,
        rows_per_file: int = 5,
        reports_rows: bool = True,
        on_export: Callable[[], None] | None = None,
    ) -> None:
        self.files_per_export = files_per_export
        self.rows_per_file = rows_per_file
        self.last_query: Any = None
        self.reports_rows = reports_rows
        self.on_export = on_export
        self.days = days or []
        self.inserts: list[tuple[str, dict[str, Any]]] = []
        self.objects: list[str] = []
        self.listings = 0
        self.source_unproven = 0
        self.source_missing = 0
        self.source_merged = 0
        self.source_rewritten = 0

    def execute(
        self, query: str, params: object = None, settings: dict[str, Any] | None = None
    ) -> list[tuple[Any, ...]]:
        if "INSERT INTO FUNCTION" in query:
            self.inserts.append((query, settings or {}))
            url = re.search(r"s3\(\s*'([^']+)'", query)
            assert url is not None
            self.objects += [url[1].replace("{_partition_id}", str(index)) for index in range(self.files_per_export)]
            written = self.files_per_export * self.rows_per_file
            if self.reports_rows:
                self.last_query = SimpleNamespace(progress=SimpleNamespace(written_rows=written))
            if self.on_export is not None:
                self.on_export()
            return []
        if "system.tables" in query:
            return [("default", "MergeTree", "")]
        if "system.parts" in query:
            return [(self.source_unproven, self.source_missing, self.source_merged, self.source_rewritten)]
        if "GROUP BY day" in query:
            return list(self.days)
        if "'One'" in query:
            self.listings += 1
            pattern = re.search(r"s3\('([^']+)'", query)
            assert pattern is not None
            matched = [(url.rsplit("/", 1)[1],) for url in sorted(self.objects) if fnmatch(url, pattern[1])]
            if not matched and (settings or {}).get("s3_throw_on_zero_files_match"):
                raise ClickHouseError(f"Can not match any files with path {pattern[1]}")
            return matched
        return [(10,)]


class _CaptureExportClickHouse:
    def __init__(self, client: Client) -> None:
        self._client = client
        self.last_query: Any = None
        self.export_sql: str | None = None

    def execute(self, query: str, params: Any = None, settings: Any = None) -> Any:
        if "INSERT INTO FUNCTION s3" in query:
            self.export_sql = query
            return []
        if params:
            return self._client.execute(query, params, settings=settings)
        if settings:
            return self._client.execute(query, settings=settings)
        return self._client.execute(query)


def _capture_events_export_sql(
    client: Client,
    *,
    target: DucklingTarget,
    config: DucklingBackfillConfig,
    team_id: int = 1,
) -> str:
    wrapper = _CaptureExportClickHouse(client)
    export_events_to_duckling_s3(
        context=MagicMock(),
        client=wrapper,
        config=config,
        target=target,
        team_id=team_id,
        date=datetime(2026, 6, 17),
        run_id="run1",
        settings={},
        columns="team_id",
        uses_source_inserted_at=True,
    )
    assert wrapper.export_sql is not None
    return wrapper.export_sql


def _events_guard_select(export_sql: str) -> str:
    start = export_sql.index("FROM events AS source_events")
    end = export_sql.index("SETTINGS s3_truncate_on_insert")
    return "SELECT count() " + export_sql[start:end]


def _single_shard_cluster(client: Client) -> str:
    rows = client.execute(
        "SELECT cluster FROM system.clusters GROUP BY cluster HAVING count() = 1 ORDER BY cluster LIMIT 1"
    )
    assert rows
    return rows[0][0]


class TestEventsSourceInsertedAtProvenance:
    DAY = datetime(2026, 6, 17)

    @staticmethod
    def _create(
        client: Client,
        table: str,
        columns: str = "",
        *,
        partition_by: str = "toYYYYMM(timestamp)",
    ) -> None:
        client.execute(f"DROP TABLE IF EXISTS {table} SYNC")
        client.execute(
            f"CREATE TABLE {table} (team_id Int64, timestamp DateTime64(6, 'UTC'), id UInt32{columns}) "
            f"ENGINE=MergeTree PARTITION BY {partition_by} ORDER BY (team_id, toDate(timestamp), id)"
        )
        client.execute(f"SYSTEM STOP MERGES {table}")

    def test_blocks_missing_column_parts_before_and_after_a_merge(self):
        table = f"test_source_inserted_at_{uuid4().hex}"
        with get_client_from_pool() as client:
            try:
                self._create(client, table)
                client.execute(f"INSERT INTO {table} (team_id, timestamp, id) VALUES (1, '2026-06-17 10:00:00', 1)")
                client.execute(
                    f"ALTER TABLE {table} ADD COLUMN inserted_at Nullable(DateTime64(6, 'UTC')) DEFAULT NULL"
                )
                client.execute(f"INSERT INTO {table} (team_id, timestamp, id) VALUES (1, '2026-06-17 11:00:00', 2)")
                client.execute(f"ALTER TABLE {table} MODIFY COLUMN inserted_at DEFAULT now64()")
                client.execute(f"INSERT INTO {table} (team_id, timestamp, id) VALUES (1, '2026-06-17 12:00:00', 3)")
                assert client.execute(f"SELECT inserted_at FROM {table} WHERE id = 1")[0][0] is not None

                with pytest.raises(ValueError, match="do not store inserted_at"):
                    _validate_events_source_inserted_at_provenance(client, table=table, team_id=1, dates=[self.DAY])

                client.execute(f"SYSTEM START MERGES {table}")
                client.execute(f"OPTIMIZE TABLE {table} FINAL")
                assert client.execute(f"SELECT inserted_at FROM {table} WHERE id = 1")[0][0] is not None

                with pytest.raises(ValueError, match="produced by a merge"):
                    _validate_events_source_inserted_at_provenance(client, table=table, team_id=1, dates=[self.DAY])
            finally:
                client.execute(f"DROP TABLE IF EXISTS {table} SYNC")

    def test_blocks_a_mutated_part_that_materialized_inserted_at(self):
        table = f"test_source_inserted_at_{uuid4().hex}"
        with get_client_from_pool() as client:
            try:
                self._create(client, table)
                client.execute(f"INSERT INTO {table} (team_id, timestamp, id) VALUES (1, '2026-06-17 10:00:00', 1)")
                client.execute(
                    f"ALTER TABLE {table} ADD COLUMN inserted_at Nullable(DateTime64(6, 'UTC')) DEFAULT NULL"
                )
                client.execute(f"ALTER TABLE {table} MODIFY COLUMN inserted_at DEFAULT now64()")
                client.execute(f"SYSTEM START MERGES {table}")
                client.execute(f"ALTER TABLE {table} MATERIALIZE COLUMN inserted_at SETTINGS mutations_sync=2")
                assert client.execute(f"SELECT inserted_at FROM {table} WHERE id = 1")[0][0] is not None

                with pytest.raises(ValueError, match="rewritten by a mutation"):
                    _validate_events_source_inserted_at_provenance(client, table=table, team_id=1, dates=[self.DAY])
            finally:
                client.execute(f"DROP TABLE IF EXISTS {table} SYNC")

    def test_allows_active_parts_that_store_inserted_at_without_a_merge(self):
        table = f"test_source_inserted_at_{uuid4().hex}"
        with get_client_from_pool() as client:
            try:
                self._create(
                    client,
                    table,
                    ", inserted_at Nullable(DateTime64(6, 'UTC')) DEFAULT now64()",
                )
                client.execute(f"INSERT INTO {table} (team_id, timestamp, id) VALUES (1, '2026-06-17 10:00:00', 1)")
                client.execute(
                    f"INSERT INTO {table} (team_id, timestamp, id, inserted_at) "
                    "VALUES (1, '2026-06-17 11:00:00', 2, '2024-01-01 00:00:00.000000')"
                )

                _validate_events_source_inserted_at_provenance(client, table=table, team_id=1, dates=[self.DAY])

                client.execute(f"SYSTEM START MERGES {table}")
                client.execute(f"OPTIMIZE TABLE {table} FINAL")
                with pytest.raises(ValueError, match="produced by a merge"):
                    _validate_events_source_inserted_at_provenance(client, table=table, team_id=1, dates=[self.DAY])
            finally:
                client.execute(f"DROP TABLE IF EXISTS {table} SYNC")

    def test_scopes_parts_to_the_exported_team_and_day(self):
        table = f"test_source_inserted_at_{uuid4().hex}"
        with get_client_from_pool() as client:
            try:
                self._create(
                    client,
                    table,
                    ", inserted_at DateTime64(6, 'UTC') DEFAULT now64()",
                    partition_by="(toYYYYMM(timestamp), team_id)",
                )
                client.execute(f"INSERT INTO {table} (team_id, timestamp, id) VALUES (1, '2026-06-17 10:00:00', 1)")
                client.execute(f"INSERT INTO {table} (team_id, timestamp, id) VALUES (1, '2026-06-17 11:00:00', 2)")
                client.execute(f"INSERT INTO {table} (team_id, timestamp, id) VALUES (2, '2026-06-17 10:00:00', 3)")
                client.execute(f"INSERT INTO {table} (team_id, timestamp, id) VALUES (2, '2026-06-17 11:00:00', 4)")
                client.execute(f"SYSTEM START MERGES {table}")
                client.execute(f"OPTIMIZE TABLE {table} PARTITION ('202606', 2) FINAL")

                _validate_events_source_inserted_at_provenance(client, table=table, team_id=1, dates=[self.DAY])
                with pytest.raises(ValueError, match="produced by a merge"):
                    _validate_events_source_inserted_at_provenance(client, table=table, team_id=2, dates=[self.DAY])
            finally:
                client.execute(f"DROP TABLE IF EXISTS {table} SYNC")

    def test_checks_a_distributed_table_through_its_local_parts(self):
        local = f"test_source_inserted_at_{uuid4().hex}"
        distributed = f"test_source_inserted_at_dist_{uuid4().hex}"
        with get_client_from_pool() as client:
            try:
                cluster = _single_shard_cluster(client)
                database = client.execute("SELECT currentDatabase()")[0][0]
                self._create(client, local, ", inserted_at DateTime64(6, 'UTC') DEFAULT now64()")
                client.execute(
                    f"CREATE TABLE {distributed} AS {local} "
                    f"ENGINE=Distributed('{cluster}', '{database}', '{local}', rand())"
                )
                client.execute(
                    f"INSERT INTO {distributed} (team_id, timestamp, id) VALUES (1, '2026-06-17 10:00:00', 1)"
                )

                _validate_events_source_inserted_at_provenance(client, table=distributed, team_id=1, dates=[self.DAY])

                client.execute(f"SYSTEM START MERGES {local}")
                client.execute(f"OPTIMIZE TABLE {local} FINAL")
                with pytest.raises(ValueError, match="produced by a merge"):
                    _validate_events_source_inserted_at_provenance(
                        client, table=distributed, team_id=1, dates=[self.DAY]
                    )
            finally:
                client.execute(f"DROP TABLE IF EXISTS {distributed} SYNC")
                client.execute(f"DROP TABLE IF EXISTS {local} SYNC")

    def test_counts_a_selected_part_without_matching_active_metadata_as_unproven(self):
        table = f"test_source_inserted_at_{uuid4().hex}"
        with get_client_from_pool() as client:
            try:
                self._create(client, table, ", inserted_at Nullable(DateTime64(6, 'UTC')) DEFAULT now64()")
                client.execute(f"INSERT INTO {table} (team_id, timestamp, id) VALUES (1, '2026-06-17 10:00:00', 1)")
                client.execute(f"INSERT INTO {table} (team_id, timestamp, id) VALUES (1, '2026-06-17 11:00:00', 2)")
                old_name, old_data_version = client.execute(
                    f"SELECT name, data_version FROM system.parts "
                    "WHERE database = currentDatabase() AND table = %(table)s AND active LIMIT 1",
                    {"table": table},
                )[0]
                client.execute(f"SYSTEM START MERGES {table}")
                client.execute(f"OPTIMIZE TABLE {table} FINAL")
                database = client.execute("SELECT currentDatabase()")[0][0]
                proof_sql = _events_source_part_proof_sql(
                    database,
                    table,
                    date_start=date(2026, 6, 17),
                    date_end=date(2026, 6, 18),
                )
                selected_parts_sql = (
                    f"SELECT {database!r} AS database, {table!r} AS table, "
                    f"{old_name!r} AS name, {int(old_data_version)} AS data_version"
                )

                for join_use_nulls in (0, 1):
                    rows = client.execute(
                        _events_source_part_proof_summary_sql(selected_parts_sql, proof_sql),
                        settings={"join_use_nulls": join_use_nulls},
                    )
                    assert rows == [(1, 0, 0, 0)]
            finally:
                client.execute(f"SYSTEM START MERGES {table}")
                client.execute(f"DROP TABLE IF EXISTS {table} SYNC")

    def test_bounds_part_proof_to_the_exported_date(self):
        table = f"test_source_inserted_at_{uuid4().hex}"
        with get_client_from_pool() as client:
            try:
                self._create(client, table, ", inserted_at Nullable(DateTime64(6, 'UTC')) DEFAULT now64()")
                client.execute(f"INSERT INTO {table} (team_id, timestamp, id) VALUES (1, '2026-05-01 10:00:00', 1)")
                client.execute(f"INSERT INTO {table} (team_id, timestamp, id) VALUES (1, '2026-06-17 10:00:00', 2)")
                database = client.execute("SELECT currentDatabase()")[0][0]
                june_part = client.execute(
                    f"SELECT DISTINCT _part FROM {table} WHERE team_id = 1 AND toDate(timestamp) = '2026-06-17'"
                )[0][0]

                proof_sql = _events_source_part_proof_sql(
                    database,
                    table,
                    date_start=date(2026, 6, 17),
                    date_end=date(2026, 6, 18),
                )
                rows = client.execute(f"SELECT name FROM ({proof_sql}) ORDER BY name")

                assert rows == [(june_part,)]
            finally:
                client.execute(f"SYSTEM START MERGES {table}")
                client.execute(f"DROP TABLE IF EXISTS {table} SYNC")

    def test_export_query_guard_fails_closed_for_unproven_source_parts(self):
        database = f"test_export_guard_{uuid4().hex[:8]}"
        target = DucklingTarget(team_id=1, organization_id="org-1", bucket="bkt", bucket_region="us-east-1")
        config = DucklingBackfillConfig(dry_run=False, skip_ducklake_registration=True)
        with get_client_from_pool() as client:
            original_database = client.execute("SELECT currentDatabase()")[0][0]
            client.execute(f"CREATE DATABASE {database}")
            try:
                client.execute(f"USE {database}")

                def capture_export() -> str:
                    return _capture_events_export_sql(client, target=target, config=config)

                client.execute(
                    "CREATE TABLE events (team_id Int64, timestamp DateTime64(6, 'UTC'), id UInt32, "
                    "inserted_at Nullable(DateTime64(6, 'UTC')) DEFAULT now64()) "
                    "ENGINE=MergeTree PARTITION BY toYYYYMM(timestamp) ORDER BY (team_id, toDate(timestamp), id)"
                )
                client.execute("SYSTEM STOP MERGES events")
                client.execute("INSERT INTO events (team_id, timestamp, id) VALUES (1, '2026-06-17 10:00:00', 1)")

                proven_export = capture_export()
                assert client.execute(_events_guard_select(proven_export)) == [(1,)]

                client.execute("SYSTEM START MERGES events")
                client.execute("DROP TABLE events SYNC")
                client.execute(
                    "CREATE TABLE events (team_id Int64, timestamp DateTime64(6, 'UTC'), id UInt32) "
                    "ENGINE=MergeTree PARTITION BY toYYYYMM(timestamp) ORDER BY (team_id, toDate(timestamp), id)"
                )
                client.execute("SYSTEM STOP MERGES events")
                client.execute("INSERT INTO events (team_id, timestamp, id) VALUES (1, '2026-06-17 10:00:00', 1)")
                client.execute(
                    "ALTER TABLE events ADD COLUMN inserted_at Nullable(DateTime64(6, 'UTC')) DEFAULT now64()"
                )

                missing_column_export = capture_export()
                with pytest.raises(ClickHouseError, match=EVENTS_SOURCE_INSERTED_AT_PROVENANCE_GUARD_ERROR):
                    client.execute(_events_guard_select(missing_column_export))

                client.execute("INSERT INTO events (team_id, timestamp, id) VALUES (1, '2026-06-17 11:00:00', 2)")
                client.execute("SYSTEM START MERGES events")
                client.execute("OPTIMIZE TABLE events FINAL")

                merged_export = capture_export()
                with pytest.raises(ClickHouseError, match=EVENTS_SOURCE_INSERTED_AT_PROVENANCE_GUARD_ERROR):
                    client.execute(_events_guard_select(merged_export))
            finally:
                client.execute(f"USE {original_database}")
                client.execute(f"DROP DATABASE IF EXISTS {database} SYNC")

    def test_export_query_guard_rejects_a_source_table_cutover(self):
        database = f"test_export_guard_cutover_{uuid4().hex[:8]}"
        proven_table = f"proven_events_{uuid4().hex[:8]}"
        unproven_table = f"unproven_events_{uuid4().hex[:8]}"
        target = DucklingTarget(team_id=1, organization_id="org-1", bucket="bkt", bucket_region="us-east-1")
        config = DucklingBackfillConfig(dry_run=False, skip_ducklake_registration=True)
        with get_client_from_pool() as client:
            original_database = client.execute("SELECT currentDatabase()")[0][0]
            cluster = _single_shard_cluster(client)
            client.execute(f"CREATE DATABASE {database}")
            try:
                client.execute(f"USE {database}")
                client.execute(
                    f"CREATE TABLE {proven_table} (team_id Int64, timestamp DateTime64(6, 'UTC'), id UInt32, "
                    "inserted_at Nullable(DateTime64(6, 'UTC')) DEFAULT now64()) "
                    "ENGINE=MergeTree PARTITION BY toYYYYMM(timestamp) ORDER BY (team_id, toDate(timestamp), id)"
                )
                client.execute(f"SYSTEM STOP MERGES {proven_table}")
                client.execute(
                    f"INSERT INTO {proven_table} (team_id, timestamp, id) VALUES (1, '2026-06-17 10:00:00', 1)"
                )
                client.execute(
                    f"CREATE TABLE {unproven_table} (team_id Int64, timestamp DateTime64(6, 'UTC'), id UInt32) "
                    "ENGINE=MergeTree PARTITION BY toYYYYMM(timestamp) ORDER BY (team_id, toDate(timestamp), id)"
                )
                client.execute(f"SYSTEM STOP MERGES {unproven_table}")
                client.execute(
                    f"INSERT INTO {unproven_table} (team_id, timestamp, id) VALUES (1, '2026-06-17 11:00:00', 2)"
                )
                client.execute(
                    f"ALTER TABLE {unproven_table} ADD COLUMN inserted_at "
                    "Nullable(DateTime64(6, 'UTC')) DEFAULT now64()"
                )
                proven_parts = client.execute(
                    "SELECT name, data_version FROM system.parts "
                    "WHERE database = currentDatabase() AND table = %(table)s AND active",
                    {"table": proven_table},
                )
                unproven_parts = client.execute(
                    "SELECT name, data_version FROM system.parts "
                    "WHERE database = currentDatabase() AND table = %(table)s AND active",
                    {"table": unproven_table},
                )
                assert proven_parts == unproven_parts
                client.execute(
                    f"CREATE TABLE events AS {proven_table} "
                    f"ENGINE=Distributed('{cluster}', '{database}', '{proven_table}', rand())"
                )
                client.execute(
                    f"CREATE TABLE events_other AS {proven_table} "
                    f"ENGINE=Distributed('{cluster}', '{database}', '{unproven_table}', rand())"
                )
                export_sql = _capture_events_export_sql(client, target=target, config=config)

                client.execute("EXCHANGE TABLES events AND events_other")

                with pytest.raises(ClickHouseError, match=EVENTS_SOURCE_INSERTED_AT_PROVENANCE_GUARD_ERROR):
                    client.execute(_events_guard_select(export_sql))
            finally:
                client.execute(f"USE {original_database}")
                for table in ("events", "events_other", proven_table, unproven_table):
                    client.execute(f"DROP TABLE IF EXISTS {database}.{table} SYNC")
                client.execute(f"DROP DATABASE IF EXISTS {database} SYNC")

    def test_export_query_guard_checks_a_remote_unproven_shard(self):
        with get_client_from_pool() as client:
            if not client.execute("SELECT count() FROM system.clusters WHERE cluster = 'posthog_two_shards'")[0][0]:
                pytest.skip("posthog_two_shards cluster is not configured")
            database = f"test_export_guard_two_shard_{uuid4().hex[:8]}"
            local_table = f"local_events_{uuid4().hex[:8]}"
            original_database = client.execute("SELECT currentDatabase()")[0][0]
            created_shard_databases = []
            for shard_database in ("shard1", "shard2"):
                if not client.execute(
                    "SELECT count() FROM system.databases WHERE name = %(name)s",
                    {"name": shard_database},
                )[0][0]:
                    client.execute(f"CREATE DATABASE {shard_database}")
                    created_shard_databases.append(shard_database)
            client.execute(f"CREATE DATABASE {database}")
            try:
                client.execute(f"USE {database}")
                client.execute(
                    f"CREATE TABLE shard1.{local_table} (team_id Int64, timestamp DateTime64(6, 'UTC'), id UInt32, "
                    "inserted_at Nullable(DateTime64(6, 'UTC')) DEFAULT now64()) "
                    "ENGINE=MergeTree PARTITION BY toYYYYMM(timestamp) ORDER BY (team_id, toDate(timestamp), id)"
                )
                client.execute(f"SYSTEM STOP MERGES shard1.{local_table}")
                client.execute(
                    f"INSERT INTO shard1.{local_table} (team_id, timestamp, id) VALUES (1, '2026-06-17 10:00:00', 1)"
                )
                client.execute(
                    f"CREATE TABLE shard2.{local_table} (team_id Int64, timestamp DateTime64(6, 'UTC'), id UInt32) "
                    "ENGINE=MergeTree PARTITION BY toYYYYMM(timestamp) ORDER BY (team_id, toDate(timestamp), id)"
                )
                client.execute(f"SYSTEM STOP MERGES shard2.{local_table}")
                client.execute(
                    f"INSERT INTO shard2.{local_table} (team_id, timestamp, id) VALUES (1, '2026-06-17 11:00:00', 2)"
                )
                client.execute(
                    f"ALTER TABLE shard2.{local_table} ADD COLUMN inserted_at "
                    "Nullable(DateTime64(6, 'UTC')) DEFAULT now64()"
                )
                client.execute(
                    f"CREATE TABLE events AS shard1.{local_table} "
                    f"ENGINE=Distributed('posthog_two_shards', '', '{local_table}', rand())"
                )
                target = DucklingTarget(team_id=1, organization_id="org-1", bucket="bkt", bucket_region="us-east-1")
                config = DucklingBackfillConfig(dry_run=False, skip_ducklake_registration=True)

                with pytest.raises(ValueError, match="1 active part\\(s\\) do not store inserted_at"):
                    _validate_events_source_inserted_at_provenance(client, team_id=1, dates=[self.DAY])
                unproven_export = _capture_events_export_sql(client, target=target, config=config)
                with pytest.raises(ClickHouseError, match=EVENTS_SOURCE_INSERTED_AT_PROVENANCE_GUARD_ERROR):
                    client.execute(_events_guard_select(unproven_export))

                client.execute(f"SYSTEM START MERGES shard2.{local_table}")
                client.execute(f"DROP TABLE shard2.{local_table} SYNC")
                client.execute(
                    f"CREATE TABLE shard2.{local_table} (team_id Int64, timestamp DateTime64(6, 'UTC'), id UInt32, "
                    "inserted_at Nullable(DateTime64(6, 'UTC')) DEFAULT now64()) "
                    "ENGINE=MergeTree PARTITION BY toYYYYMM(timestamp) ORDER BY (team_id, toDate(timestamp), id)"
                )
                client.execute(
                    f"INSERT INTO shard2.{local_table} (team_id, timestamp, id) VALUES (1, '2026-06-17 11:00:00', 2)"
                )

                _validate_events_source_inserted_at_provenance(client, team_id=1, dates=[self.DAY])
                proven_export = _capture_events_export_sql(client, target=target, config=config)
                assert client.execute(_events_guard_select(proven_export)) == [(2,)]
            finally:
                client.execute(f"USE {original_database}")
                client.execute(f"DROP TABLE IF EXISTS {database}.events SYNC")
                client.execute(f"DROP TABLE IF EXISTS shard1.{local_table} SYNC")
                client.execute(f"DROP TABLE IF EXISTS shard2.{local_table} SYNC")
                client.execute(f"DROP DATABASE IF EXISTS {database} SYNC")
                for shard_database in reversed(created_shard_databases):
                    client.execute(f"DROP DATABASE IF EXISTS {shard_database} SYNC")


class TestEventsSchemaCompatibility:
    TARGET = DucklingTarget(team_id=2, organization_id="org-1", bucket="bkt", bucket_region="us-east-1")

    @staticmethod
    def _connect(tmp_path):
        catalog_path = os.path.join(str(tmp_path), "test.ducklake")
        data_path = os.path.join(str(tmp_path), "data")
        os.makedirs(data_path, exist_ok=True)
        conn = duckdb.connect()
        conn.execute("INSTALL ducklake")
        conn.execute("LOAD ducklake")
        conn.execute(f"ATTACH 'ducklake:{catalog_path}' AS {DUCKLAKE_ALIAS} (DATA_PATH '{data_path}')")
        conn.execute(f"CREATE SCHEMA IF NOT EXISTS {DUCKLAKE_ALIAS}.posthog")
        conn.execute("SET TimeZone = 'UTC'")
        return conn

    @classmethod
    @contextmanager
    def _ducklake(cls):
        with tempfile.TemporaryDirectory() as directory:
            conn = cls._connect(directory)
            try:
                yield conn, directory
            finally:
                conn.close()

    @staticmethod
    def _create_events_table(conn, extra_columns: Collection[str] = ()) -> None:
        extra = "".join(f",\n    {column}" for column in extra_columns)
        conn.execute(
            f"""CREATE TABLE IF NOT EXISTS {{catalog}}.posthog.{{table}} (
{EVENTS_TABLE_COMMON_COLUMNS}{extra},
    _inserted_at TIMESTAMPTZ
)""".format(catalog=DUCKLAKE_ALIAS, table="events")
        )

    @staticmethod
    def _register_events_file(conn, tmp_path, *, day: str = "2026-06-17", source_inserted_at: str | None = None):
        path = os.path.join(str(tmp_path), f"events_{day}.parquet")
        conn.execute(
            f"COPY ({_events_rows_select(1, 'old', f'{day} 12:00:00+00', source_inserted_at=source_inserted_at)}) "
            f"TO '{path}' (FORMAT PARQUET)"
        )
        conn.execute(
            f"CALL ducklake_add_data_files('{DUCKLAKE_ALIAS}', 'events', '{path}', schema => 'posthog', "
            "allow_missing => true)"
        )

    def _run(self, conn, clickhouse, config, *, partition_key="2_2026-06-17", glob_files=None):
        adapter = cast("psycopg.Connection[Any]", _DuckdbPsycopgAdapter(conn))
        cluster = MagicMock()
        cluster.any_host_by_role.side_effect = lambda fn, **_: MagicMock(result=MagicMock(return_value=fn(clickhouse)))
        context = MagicMock(partition_key=partition_key)
        context.run.run_id = "0123456789abcdef-run"

        def run_op(what: str, op: Any, **_kwargs: Any) -> Any:
            if what in {
                "read events destination schema",
                "drop events table",
                "ensure events table",
                "validate events schema",
                "validate existing events schema",
                "check v1 replacement on v1 table",
            } or what.startswith(("delete events partition ", "register events files ")):
                return op(adapter)
            return 0

        with (
            patch("posthog.dags.events_backfill_to_duckling._resolve_duckling_target", return_value=self.TARGET),
            patch("posthog.dags.events_backfill_to_duckling.backfills_through_trino", return_value=False),
            patch("posthog.dags.events_backfill_to_duckling._get_cluster", return_value=cluster),
            patch("posthog.dags.events_backfill_to_duckling._glob_run_files", return_value=glob_files or []),
            patch("posthog.dags.events_backfill_to_duckling._DuckgresSession") as duckgres,
            patch("posthog.dags.events_backfill_to_duckling.record_duckling_backfill_workload"),
        ):
            duckgres.return_value.run.side_effect = run_op
            _run_duckling_events_backfill(context, config)

    @staticmethod
    def _assert_export_columns(insert: str, export_source: bool) -> None:
        assert "now64(6) as _inserted_at" in insert
        if export_source:
            assert "    inserted_at,\n" in insert
            assert f"    toInt16(1) as {EVENTS_SOURCE_INSERTED_AT_MARKER_COLUMN},\n" in insert
        else:
            assert "    inserted_at,\n" not in insert
            assert EVENTS_SOURCE_INSERTED_AT_MARKER_COLUMN not in insert

    @parameterized.expand(
        [
            ("missing_table_v1_export", None, False, EXPECTED_DUCKLAKE_EVENTS_COLUMNS, False),
            ("missing_table_v2_export", None, True, EXPECTED_DUCKLAKE_EVENTS_COLUMNS_V2, True),
            ("v1_table_v1_export", EVENTS_TABLE_DDL, False, EXPECTED_DUCKLAKE_EVENTS_COLUMNS, False),
            ("v2_table_derives_v2_export", EVENTS_TABLE_DDL_V2, False, EXPECTED_DUCKLAKE_EVENTS_COLUMNS_V2, True),
            ("v2_table_v2_export", EVENTS_TABLE_DDL_V2, True, EXPECTED_DUCKLAKE_EVENTS_COLUMNS_V2, True),
        ]
    )
    @time_machine.travel(datetime(2026, 7, 1, tzinfo=UTC), tick=False)
    def test_compatible_events_schemas(
        self, _name, table_ddl, config_opt_in, expected_columns, expected_source_inserted_at
    ):
        with self._ducklake() as (conn, _directory):
            if table_ddl is not None:
                conn.execute(table_ddl.format(catalog=DUCKLAKE_ALIAS, table="events"))
            clickhouse = _FakeExportClickHouse(files_per_export=1)

            self._run(
                conn,
                clickhouse,
                DucklingBackfillConfig(
                    events_export_source_inserted_at=config_opt_in,
                    cleanup_existing_partition_data=False,
                ),
            )

            columns = {row[0] for row in conn.execute(f"DESCRIBE {DUCKLAKE_ALIAS}.posthog.events").fetchall()}

        assert columns == expected_columns
        [(insert, _settings)] = clickhouse.inserts
        self._assert_export_columns(insert, expected_source_inserted_at)

    @parameterized.expand([("default_config", False), ("new_table_opt_in", True)])
    @time_machine.travel(datetime(2026, 7, 1, tzinfo=UTC), tick=False)
    def test_fresh_day_on_a_migrated_destination_derives_v2_export(self, _name, opt_in):
        with self._ducklake() as (conn, directory):
            conn.execute(EVENTS_TABLE_DDL_V2.format(catalog=DUCKLAKE_ALIAS, table="events"))
            self._register_events_file(conn, directory, day="2026-06-16")
            clickhouse = _FakeExportClickHouse(files_per_export=1)
            config = DucklingBackfillConfig(
                events_export_source_inserted_at=opt_in,
                cleanup_existing_partition_data=True,
            )

            self._run(conn, clickhouse, config)
            rows = conn.execute(f"SELECT uuid FROM {DUCKLAKE_ALIAS}.posthog.events").fetchall()

        assert rows == [("old-0",)]
        assert len(clickhouse.inserts) == 1
        self._assert_export_columns(clickhouse.inserts[0][0], True)

    @parameterized.expand(
        [
            (
                "missing_marker",
                ["inserted_at TIMESTAMPTZ"],
                "missing columns required for events_export_source_inserted_at: ['_source_inserted_at_version']",
            ),
            (
                "missing_inserted_at",
                [f"{EVENTS_SOURCE_INSERTED_AT_MARKER_COLUMN} SMALLINT"],
                "missing columns required for events_export_source_inserted_at: ['inserted_at']",
            ),
            (
                "wrong_inserted_at_type",
                ["inserted_at TIMESTAMP", f"{EVENTS_SOURCE_INSERTED_AT_MARKER_COLUMN} SMALLINT"],
                "{'inserted_at': (('TIMESTAMP', True), ('TIMESTAMP WITH TIME ZONE', True))}",
            ),
            (
                "wrong_marker_type",
                ["inserted_at TIMESTAMPTZ", f"{EVENTS_SOURCE_INSERTED_AT_MARKER_COLUMN} INTEGER"],
                "{'_source_inserted_at_version': (('INTEGER', True), ('SMALLINT', True))}",
            ),
            (
                "non_nullable_inserted_at",
                ["inserted_at TIMESTAMPTZ NOT NULL", f"{EVENTS_SOURCE_INSERTED_AT_MARKER_COLUMN} SMALLINT"],
                "{'inserted_at': (('TIMESTAMP WITH TIME ZONE', False), ('TIMESTAMP WITH TIME ZONE', True))}",
            ),
            (
                "non_nullable_marker",
                ["inserted_at TIMESTAMPTZ", f"{EVENTS_SOURCE_INSERTED_AT_MARKER_COLUMN} SMALLINT NOT NULL"],
                "{'_source_inserted_at_version': (('SMALLINT', False), ('SMALLINT', True))}",
            ),
        ]
    )
    @time_machine.travel(datetime(2026, 7, 1, tzinfo=UTC), tick=False)
    def test_incompatible_events_schema_fails_before_export(self, _name, extra_columns, expected_error):
        with self._ducklake() as (conn, _directory):
            self._create_events_table(conn, extra_columns)
            clickhouse = _FakeExportClickHouse(files_per_export=1)

            with pytest.raises(DuckLakeTableLayoutError) as raised:
                self._run(
                    conn,
                    clickhouse,
                    DucklingBackfillConfig(cleanup_existing_partition_data=False),
                )

        assert clickhouse.inserts == []
        assert expected_error in str(raised.value)

    @time_machine.travel(datetime(2026, 7, 1, tzinfo=UTC), tick=False)
    def test_skip_schema_validation_cannot_bypass_existing_v2_schema(self):
        with self._ducklake() as (conn, _directory):
            conn.execute(EVENTS_TABLE_DDL_V2.format(catalog=DUCKLAKE_ALIAS, table="events"))
            clickhouse = _FakeExportClickHouse(files_per_export=1)

            with pytest.raises(ValueError, match="events_export_source_inserted_at requires schema validation"):
                self._run(
                    conn,
                    clickhouse,
                    DucklingBackfillConfig(skip_schema_validation=True),
                )

        assert clickhouse.inserts == []

    @time_machine.travel(datetime(2026, 7, 1, tzinfo=UTC), tick=False)
    def test_export_only_v1_does_not_open_duckgres_for_an_existing_v2_table(self):
        with self._ducklake() as (conn, _directory):
            conn.execute(EVENTS_TABLE_DDL_V2.format(catalog=DUCKLAKE_ALIAS, table="events"))
            clickhouse = _FakeExportClickHouse(files_per_export=1)
            cluster = MagicMock()
            cluster.any_host_by_role.side_effect = lambda fn, **_: MagicMock(
                result=MagicMock(return_value=fn(clickhouse))
            )
            context = MagicMock(partition_key="2_2026-06-17")
            context.run.run_id = "0123456789abcdef-run"

            with (
                patch("posthog.dags.events_backfill_to_duckling._resolve_duckling_target", return_value=self.TARGET),
                patch("posthog.dags.events_backfill_to_duckling.backfills_through_trino", return_value=False),
                patch("posthog.dags.events_backfill_to_duckling._get_cluster", return_value=cluster),
                patch("posthog.dags.events_backfill_to_duckling._DuckgresSession") as duckgres,
                patch("posthog.dags.events_backfill_to_duckling.record_duckling_backfill_workload"),
            ):
                _run_duckling_events_backfill(context, DucklingBackfillConfig(skip_ducklake_registration=True))
            duckgres.assert_not_called()

        assert len(clickhouse.inserts) == 1
        self._assert_export_columns(clickhouse.inserts[0][0], False)

    @time_machine.travel(datetime(2026, 7, 1, tzinfo=UTC), tick=False)
    def test_legacy_table_rejects_explicit_new_table_opt_in(self):
        with self._ducklake() as (conn, _directory):
            conn.execute(EVENTS_TABLE_DDL.format(catalog=DUCKLAKE_ALIAS, table="events"))
            clickhouse = _FakeExportClickHouse(files_per_export=1)

            with pytest.raises(
                DuckLakeTableLayoutError,
                match=r"missing columns required for events_export_source_inserted_at: \['_source_inserted_at_version', 'inserted_at'\]",
            ):
                self._run(
                    conn,
                    clickhouse,
                    DucklingBackfillConfig(
                        events_export_source_inserted_at=True,
                        cleanup_existing_partition_data=False,
                    ),
                )

        assert clickhouse.inserts == []

    @parameterized.expand(
        [
            ("lower", "inserted_at", EVENTS_SOURCE_INSERTED_AT_MARKER_COLUMN),
            ("upper", "INSERTED_AT", "_SOURCE_INSERTED_AT_VERSION"),
        ]
    )
    @time_machine.travel(datetime(2026, 7, 1, tzinfo=UTC), tick=False)
    def test_upgrade_of_registered_v1_file_with_null_initial_defaults_keeps_legacy_rows_null(
        self, _name, inserted_at_column, marker_column
    ):
        with self._ducklake() as (conn, directory):
            self._create_events_table(conn)
            self._register_events_file(conn, directory)
            conn.execute(f"ALTER TABLE {DUCKLAKE_ALIAS}.posthog.events ADD COLUMN {inserted_at_column} TIMESTAMPTZ")
            conn.execute(f"ALTER TABLE {DUCKLAKE_ALIAS}.posthog.events ADD COLUMN {marker_column} SMALLINT")

            legacy = conn.execute(
                f"SELECT inserted_at, {EVENTS_SOURCE_INSERTED_AT_MARKER_COLUMN} FROM {DUCKLAKE_ALIAS}.posthog.events"
            ).fetchall()
            clickhouse = _FakeExportClickHouse(files_per_export=1)
            self._run(
                conn,
                clickhouse,
                DucklingBackfillConfig(cleanup_existing_partition_data=False),
            )

        assert legacy == [(None, None)]
        assert len(clickhouse.inserts) == 1
        self._assert_export_columns(clickhouse.inserts[0][0], True)

    @parameterized.expand(
        [
            (
                "marker_default",
                [
                    f"ALTER TABLE {DUCKLAKE_ALIAS}.posthog.events ADD COLUMN inserted_at TIMESTAMPTZ",
                    f"ALTER TABLE {DUCKLAKE_ALIAS}.posthog.events "
                    f"ADD COLUMN {EVENTS_SOURCE_INSERTED_AT_MARKER_COLUMN} SMALLINT DEFAULT 1",
                ],
                EVENTS_SOURCE_INSERTED_AT_MARKER_COLUMN,
            ),
            (
                "mixed_case_marker_default",
                [
                    f"ALTER TABLE {DUCKLAKE_ALIAS}.posthog.events ADD COLUMN INSERTED_AT TIMESTAMPTZ",
                    f"ALTER TABLE {DUCKLAKE_ALIAS}.posthog.events "
                    "ADD COLUMN _SOURCE_INSERTED_AT_VERSION SMALLINT DEFAULT 1",
                ],
                EVENTS_SOURCE_INSERTED_AT_MARKER_COLUMN,
            ),
            (
                "inserted_at_default",
                [
                    f"ALTER TABLE {DUCKLAKE_ALIAS}.posthog.events "
                    "ADD COLUMN inserted_at TIMESTAMPTZ DEFAULT '2026-06-17 12:00:00+00'",
                    f"ALTER TABLE {DUCKLAKE_ALIAS}.posthog.events "
                    f"ADD COLUMN {EVENTS_SOURCE_INSERTED_AT_MARKER_COLUMN} SMALLINT",
                ],
                "inserted_at",
            ),
        ]
    )
    @time_machine.travel(datetime(2026, 7, 1, tzinfo=UTC), tick=False)
    def test_non_null_initial_default_on_registered_v1_file_is_rejected(self, _name, alters, column):
        with self._ducklake() as (conn, directory):
            self._create_events_table(conn)
            self._register_events_file(conn, directory)
            for alter in alters:
                conn.execute(alter)
            legacy_values = conn.execute(f"SELECT {column} FROM {DUCKLAKE_ALIAS}.posthog.events").fetchall()
            clickhouse = _FakeExportClickHouse(files_per_export=1)

            with pytest.raises(DuckLakeTableLayoutError, match="non-NULL initial default") as raised:
                self._run(
                    conn,
                    clickhouse,
                    DucklingBackfillConfig(cleanup_existing_partition_data=False),
                )

        assert legacy_values[0][0] is not None
        assert column in str(raised.value)
        assert clickhouse.inserts == []

    @parameterized.expand(
        [
            (
                "marker_default",
                [
                    "inserted_at TIMESTAMPTZ",
                    f"{EVENTS_SOURCE_INSERTED_AT_MARKER_COLUMN} SMALLINT DEFAULT 1",
                    f"extra STRUCT(inserted_at TIMESTAMPTZ, {EVENTS_SOURCE_INSERTED_AT_MARKER_COLUMN} SMALLINT)",
                ],
                EVENTS_SOURCE_INSERTED_AT_MARKER_COLUMN,
            ),
            (
                "inserted_at_default",
                [
                    "inserted_at TIMESTAMPTZ DEFAULT '2026-06-17 12:00:00+00'",
                    f"{EVENTS_SOURCE_INSERTED_AT_MARKER_COLUMN} SMALLINT",
                    f"extra STRUCT(inserted_at TIMESTAMPTZ, {EVENTS_SOURCE_INSERTED_AT_MARKER_COLUMN} SMALLINT)",
                ],
                "inserted_at",
            ),
        ]
    )
    @time_machine.travel(datetime(2026, 7, 1, tzinfo=UTC), tick=False)
    def test_nested_field_named_like_required_column_does_not_mask_initial_default(self, _name, extra_columns, column):
        with self._ducklake() as (conn, _directory):
            self._create_events_table(conn, extra_columns)
            clickhouse = _FakeExportClickHouse(files_per_export=1)

            with pytest.raises(DuckLakeTableLayoutError, match="non-NULL initial default") as raised:
                self._run(
                    conn,
                    clickhouse,
                    DucklingBackfillConfig(cleanup_existing_partition_data=False),
                )

        assert column in str(raised.value)
        assert clickhouse.inserts == []

    @time_machine.travel(datetime(2026, 7, 1, tzinfo=UTC), tick=False)
    def test_v2_replacement_replaces_legacy_and_v2_rows_in_the_day(self):
        with self._ducklake() as (conn, directory):
            conn.execute(EVENTS_TABLE_DDL_V2.format(catalog=DUCKLAKE_ALIAS, table="events"))
            old_legacy_path = os.path.join(str(directory), "old_legacy.parquet")
            old_v2_path = os.path.join(str(directory), "old_v2.parquet")
            source_inserted_at = "'2026-06-17 12:34:56+00'::TIMESTAMPTZ"
            conn.execute(
                f"COPY ({_events_rows_select(1, 'old-legacy', '2026-06-17 11:00:00+00')}) "
                f"TO '{old_legacy_path}' (FORMAT PARQUET)"
            )
            conn.execute(
                f"COPY ({_events_rows_select(1, 'old-v2', '2026-06-17 12:00:00+00', source_inserted_at=source_inserted_at)}) "
                f"TO '{old_v2_path}' (FORMAT PARQUET)"
            )
            for path in (old_legacy_path, old_v2_path):
                conn.execute(
                    f"CALL ducklake_add_data_files('{DUCKLAKE_ALIAS}', 'events', '{path}', schema => 'posthog', "
                    "allow_missing => true)"
                )
            day_dir = os.path.join(str(directory), "events", "2", "year=2026", "month=06", "day=17")
            os.makedirs(day_dir, exist_ok=True)
            new_path = os.path.join(day_dir, "new.parquet")
            conn.execute(
                f"COPY ({_events_rows_select(2, 'new', '2026-06-17 13:00:00+00', source_inserted_at=source_inserted_at)}) "
                f"TO '{new_path}' (FORMAT PARQUET)"
            )
            clickhouse = _FakeExportClickHouse(files_per_export=1)

            self._run(
                conn,
                clickhouse,
                DucklingBackfillConfig(cleanup_existing_partition_data=True),
                glob_files=[new_path],
            )
            rows = conn.execute(
                f"SELECT uuid, {EVENTS_SOURCE_INSERTED_AT_MARKER_COLUMN} FROM {DUCKLAKE_ALIAS}.posthog.events ORDER BY uuid"
            ).fetchall()

        assert rows == [("new-0", 1), ("new-1", 1)]
        self._assert_export_columns(clickhouse.inserts[0][0], True)

    @time_machine.travel(datetime(2026, 7, 1, tzinfo=UTC), tick=False)
    def test_v1_replacement_allows_v1_table_with_sparse_dates(self):
        with self._ducklake() as (conn, _directory):
            conn.execute(EVENTS_TABLE_DDL.format(catalog=DUCKLAKE_ALIAS, table="events"))
            clickhouse = _FakeExportClickHouse(files_per_export=1)
            sparse_dates = (2, [datetime(2026, 6, 1), datetime(2026, 6, 17)])

            with patch(
                "posthog.dags.events_backfill_to_duckling.parse_partition_key_dates",
                return_value=sparse_dates,
            ):
                self._run(conn, clickhouse, DucklingBackfillConfig(cleanup_existing_partition_data=True))

        assert len(clickhouse.inserts) == 2

    @parameterized.expand([("with_cleanup", True), ("without_cleanup", False)])
    @time_machine.travel(datetime(2026, 7, 1, tzinfo=UTC), tick=False)
    def test_delete_tables_is_rejected_for_v2_before_dropping_the_table(self, _name, cleanup):
        with self._ducklake() as (conn, directory):
            conn.execute(EVENTS_TABLE_DDL_V2.format(catalog=DUCKLAKE_ALIAS, table="events"))
            self._register_events_file(conn, directory)
            clickhouse = _FakeExportClickHouse(files_per_export=1)

            with pytest.raises(ValueError, match="cannot run with delete_tables"):
                self._run(
                    conn,
                    clickhouse,
                    DucklingBackfillConfig(
                        delete_tables=True,
                        cleanup_existing_partition_data=cleanup,
                    ),
                )
            columns = {row[0] for row in conn.execute(f"DESCRIBE {DUCKLAKE_ALIAS}.posthog.events").fetchall()}
            rows = conn.execute(f"SELECT count() FROM {DUCKLAKE_ALIAS}.posthog.events").fetchone()[0]

        assert columns == EXPECTED_DUCKLAKE_EVENTS_COLUMNS_V2
        assert rows == 1
        assert clickhouse.inserts == []

    @time_machine.travel(datetime(2026, 7, 1, tzinfo=UTC), tick=False)
    def test_non_null_initial_default_is_rejected_before_export(self):
        with self._ducklake() as (conn, directory):
            self._create_events_table(
                conn,
                extra_columns=[
                    "inserted_at TIMESTAMPTZ",
                    f"{EVENTS_SOURCE_INSERTED_AT_MARKER_COLUMN} SMALLINT DEFAULT 1",
                ],
            )
            self._register_events_file(conn, directory)
            clickhouse = _FakeExportClickHouse(files_per_export=1)

            with pytest.raises(DuckLakeTableLayoutError, match="non-NULL initial default"):
                self._run(
                    conn,
                    clickhouse,
                    DucklingBackfillConfig(delete_tables=False, cleanup_existing_partition_data=True),
                )

            columns = {row[0] for row in conn.execute(f"DESCRIBE {DUCKLAKE_ALIAS}.posthog.events").fetchall()}
            rows = conn.execute(f"SELECT count() FROM {DUCKLAKE_ALIAS}.posthog.events").fetchone()[0]

        assert columns == EXPECTED_DUCKLAKE_EVENTS_COLUMNS_V2
        assert rows == 1
        assert clickhouse.inserts == []

    @parameterized.expand(
        [
            ("lower", "inserted_at", EVENTS_SOURCE_INSERTED_AT_MARKER_COLUMN),
            ("upper", "INSERTED_AT", "_SOURCE_INSERTED_AT_VERSION"),
        ]
    )
    @time_machine.travel(datetime(2026, 7, 1, tzinfo=UTC), tick=False)
    def test_v1_replacement_refuses_when_table_is_upgraded_during_export(
        self, _name, inserted_at_column, marker_column
    ):
        with self._ducklake() as (conn, _directory):
            conn.execute(EVENTS_TABLE_DDL.format(catalog=DUCKLAKE_ALIAS, table="events"))

            def upgrade() -> None:
                conn.execute(f"ALTER TABLE {DUCKLAKE_ALIAS}.posthog.events ADD COLUMN {inserted_at_column} TIMESTAMPTZ")
                conn.execute(f"ALTER TABLE {DUCKLAKE_ALIAS}.posthog.events ADD COLUMN {marker_column} SMALLINT")

            clickhouse = _FakeExportClickHouse(files_per_export=1, on_export=upgrade)

            with pytest.raises(ValueError, match="Rerun after the schema upgrade"):
                self._run(conn, clickhouse, DucklingBackfillConfig(cleanup_existing_partition_data=True))

        assert len(clickhouse.inserts) == 1

    @time_machine.travel(datetime(2026, 7, 1, tzinfo=UTC), tick=False)
    def test_v1_replacement_replaces_a_populated_day_after_export(self):
        with self._ducklake() as (conn, directory):
            conn.execute(EVENTS_TABLE_DDL.format(catalog=DUCKLAKE_ALIAS, table="events"))
            self._register_events_file(conn, directory)
            day_dir = os.path.join(str(directory), "events", "2", "year=2026", "month=06", "day=17")
            os.makedirs(day_dir, exist_ok=True)
            new_path = os.path.join(day_dir, "new.parquet")
            conn.execute(
                f"COPY ({_events_rows_select(2, 'new', '2026-06-17 13:00:00+00')}) TO '{new_path}' (FORMAT PARQUET)"
            )
            clickhouse = _FakeExportClickHouse(files_per_export=1)

            self._run(
                conn,
                clickhouse,
                DucklingBackfillConfig(cleanup_existing_partition_data=True),
                glob_files=[new_path],
            )
            rows = conn.execute(f"SELECT uuid FROM {DUCKLAKE_ALIAS}.posthog.events ORDER BY uuid").fetchall()

        assert rows == [("new-0",), ("new-1",)]

    @time_machine.travel(datetime(2026, 7, 1, tzinfo=UTC), tick=False)
    def test_v1_export_failure_keeps_a_populated_day(self):
        with self._ducklake() as (conn, directory):
            conn.execute(EVENTS_TABLE_DDL.format(catalog=DUCKLAKE_ALIAS, table="events"))
            self._register_events_file(conn, directory)

            def fail_export() -> None:
                raise RuntimeError("export failed")

            clickhouse = _FakeExportClickHouse(files_per_export=1, on_export=fail_export)

            with pytest.raises(RuntimeError, match="export failed"):
                self._run(conn, clickhouse, DucklingBackfillConfig(cleanup_existing_partition_data=True))
            rows = conn.execute(f"SELECT uuid FROM {DUCKLAKE_ALIAS}.posthog.events ORDER BY uuid").fetchall()

        assert rows == [("old-0",)]

    @time_machine.travel(datetime(2026, 7, 1, tzinfo=UTC), tick=False)
    def test_v1_upgrade_during_export_keeps_a_populated_day(self):
        with self._ducklake() as (conn, directory):
            conn.execute(EVENTS_TABLE_DDL.format(catalog=DUCKLAKE_ALIAS, table="events"))
            self._register_events_file(conn, directory)
            day_dir = os.path.join(str(directory), "events", "2", "year=2026", "month=06", "day=17")
            os.makedirs(day_dir, exist_ok=True)
            new_path = os.path.join(day_dir, "new.parquet")
            conn.execute(
                f"COPY ({_events_rows_select(2, 'new', '2026-06-17 13:00:00+00')}) TO '{new_path}' (FORMAT PARQUET)"
            )

            def upgrade() -> None:
                conn.execute(f"ALTER TABLE {DUCKLAKE_ALIAS}.posthog.events ADD COLUMN inserted_at TIMESTAMPTZ")
                conn.execute(
                    f"ALTER TABLE {DUCKLAKE_ALIAS}.posthog.events "
                    f"ADD COLUMN {EVENTS_SOURCE_INSERTED_AT_MARKER_COLUMN} SMALLINT"
                )

            clickhouse = _FakeExportClickHouse(files_per_export=1, on_export=upgrade)

            with pytest.raises(ValueError, match="Rerun after the schema upgrade"):
                self._run(
                    conn,
                    clickhouse,
                    DucklingBackfillConfig(cleanup_existing_partition_data=True),
                    glob_files=[new_path],
                )
            rows = conn.execute(f"SELECT uuid FROM {DUCKLAKE_ALIAS}.posthog.events ORDER BY uuid").fetchall()

        assert rows == [("old-0",)]

    @time_machine.travel(datetime(2026, 7, 1, tzinfo=UTC), tick=False)
    def test_v1_register_rechecks_schema_when_reconnect_replays_after_upgrade(self):
        with self._ducklake() as (conn, _directory):
            conn.execute(EVENTS_TABLE_DDL.format(catalog=DUCKLAKE_ALIAS, table="events"))
            clickhouse = _FakeExportClickHouse(files_per_export=1)
            adapter = cast("psycopg.Connection[Any]", _DuckdbPsycopgAdapter(conn))
            cluster = MagicMock()
            cluster.any_host_by_role.side_effect = lambda fn, **_: MagicMock(
                result=MagicMock(return_value=fn(clickhouse))
            )
            context = MagicMock(partition_key="2_2026-06-17")
            context.run.run_id = "0123456789abcdef-run"
            register_attempts: list[int] = []

            def register_files(context, target, glob, config, conn, *, before_register=None, **kwargs):
                if before_register is not None:
                    before_register()
                register_attempts.append(1)
                conn.execute(f"ALTER TABLE {DUCKLAKE_ALIAS}.posthog.events ADD COLUMN inserted_at TIMESTAMPTZ")
                conn.execute(
                    f"ALTER TABLE {DUCKLAKE_ALIAS}.posthog.events "
                    f"ADD COLUMN {EVENTS_SOURCE_INSERTED_AT_MARKER_COLUMN} SMALLINT"
                )
                raise psycopg.OperationalError("connection reset by peer")

            def run_op(what: str, op: Any, **_kwargs: Any) -> Any:
                if what in {
                    "read events destination schema",
                    "ensure events table",
                    "validate events schema",
                    "validate existing events schema",
                    "check v1 replacement on v1 table",
                } or what.startswith("delete events partition "):
                    return op(adapter)
                if what.startswith("register events files "):
                    try:
                        return op(adapter)
                    except psycopg.OperationalError:
                        return op(adapter)
                return 0

            with (
                patch("posthog.dags.events_backfill_to_duckling._resolve_duckling_target", return_value=self.TARGET),
                patch("posthog.dags.events_backfill_to_duckling.backfills_through_trino", return_value=False),
                patch("posthog.dags.events_backfill_to_duckling._get_cluster", return_value=cluster),
                patch(
                    "posthog.dags.events_backfill_to_duckling.register_files_with_duckling",
                    side_effect=register_files,
                ),
                patch("posthog.dags.events_backfill_to_duckling._DuckgresSession") as duckgres,
                patch("posthog.dags.events_backfill_to_duckling.record_duckling_backfill_workload"),
            ):
                duckgres.return_value.run.side_effect = run_op
                with pytest.raises(ValueError, match="Rerun after the schema upgrade"):
                    _run_duckling_events_backfill(context, DucklingBackfillConfig(cleanup_existing_partition_data=True))

        assert register_attempts == [1]

    @parameterized.expand(
        [
            ("skip_schema_validation", {"skip_schema_validation": True}),
            ("skip_ducklake_registration", {"skip_ducklake_registration": True}),
        ]
    )
    @time_machine.travel(datetime(2026, 7, 1, tzinfo=UTC), tick=False)
    def test_incomplete_destination_schema_guards_are_rejected_before_export(self, _name, flag):
        context = MagicMock(partition_key="2_2026-06-17")
        context.run.run_id = "0123456789abcdef-run"
        config = DucklingBackfillConfig(events_export_source_inserted_at=True, **flag)

        with (
            patch("posthog.dags.events_backfill_to_duckling._resolve_duckling_target") as resolve_target,
            patch("posthog.dags.events_backfill_to_duckling._DuckgresSession") as duckgres,
            patch("posthog.dags.events_backfill_to_duckling.connect_backfill_catalog") as connect_catalog,
            patch("posthog.dags.events_backfill_to_duckling._get_cluster") as get_cluster,
        ):
            with pytest.raises(ValueError, match="events_export_source_inserted_at requires schema validation"):
                _run_duckling_events_backfill(context, config)

        resolve_target.assert_not_called()
        duckgres.assert_not_called()
        connect_catalog.assert_not_called()
        get_cluster.assert_not_called()

    def test_duckdb_adapter_only_translates_missing_describe_relations(self):
        conn = duckdb.connect()
        adapter = _DuckdbPsycopgAdapter(conn)

        with pytest.raises(psycopg.errors.UndefinedTable):
            adapter.execute("DESCRIBE memory.posthog.missing")
        with pytest.raises(duckdb.ParserException):
            adapter.execute("DESCRIBE memory.posthog.events garbage")
        conn.close()


class TestDuckgresPersonsExportColumns:
    @parameterized.expand(
        [
            ("bigint_column_gets_a_signed_version", "BIGINT", "2", "toInt64(p.version) AS person_version"),
            ("ubigint_column_keeps_the_unsigned_version", "UBIGINT", "2", "p.version AS person_version"),
            ("daily_run_follows_the_table_too", "BIGINT", "2_2026-06-17", "toInt64(p.version) AS person_version"),
        ]
    )
    @time_machine.travel(datetime(2026, 7, 1, tzinfo=UTC), tick=False)
    def test_exports_the_version_type_that_the_persons_table_accepts(
        self, _name, version_type, partition_key, expected_column
    ):
        clickhouse = _FakeExportClickHouse(files_per_export=1)
        cluster = MagicMock()
        cluster.any_host_by_role.side_effect = lambda fn, **_: MagicMock(result=MagicMock(return_value=fn(clickhouse)))
        conn = MagicMock()
        conn.execute.return_value.fetchall.return_value = [("person_version", version_type)]

        def run_op(what: str, op: Any, **_kwargs: Any) -> Any:
            return op(conn) if what == "read persons column types" else 0

        context = MagicMock(partition_key=partition_key)
        context.run.run_id = "0123456789abcdef-run"
        target = TestBackfillThroughTrino.TARGET
        with (
            patch("posthog.dags.events_backfill_to_duckling._resolve_duckling_target", return_value=target),
            patch("posthog.dags.events_backfill_to_duckling.backfills_through_trino", return_value=False),
            patch("posthog.dags.events_backfill_to_duckling._get_cluster", return_value=cluster),
            patch("posthog.dags.events_backfill_to_duckling._DuckgresSession") as duckgres,
            patch("posthog.dags.events_backfill_to_duckling.record_duckling_backfill_workload"),
        ):
            duckgres.return_value.run.side_effect = run_op
            _run_duckling_persons_backfill(
                context,
                DucklingBackfillConfig(
                    create_tables_if_missing=False, skip_schema_validation=True, cleanup_existing_partition_data=False
                ),
            )

        (insert, _settings) = clickhouse.inserts[0]
        assert expected_column in insert


class TestBackfillThroughTrino:
    TARGET = DucklingTarget(
        team_id=2,
        organization_id="org-1",
        bucket="bkt",
        bucket_region="us-east-1",
        events_table="events_team_2",
        persons_table="persons_team_2",
    )

    def _run(
        self,
        run,
        partition_key: str,
        clickhouse: _FakeExportClickHouse,
        config: DucklingBackfillConfig,
        catalog: _FakeTrinoBackfillCatalog | None = None,
        org_on_flag: bool = True,
        duckgres_refuses: bool = False,
        duckgres_host: str = "org-1.dw.us.postwh.com",
        runs: int = 2,
    ):
        catalog = catalog or _FakeTrinoBackfillCatalog()
        cluster = MagicMock()
        cluster.any_host_by_role.side_effect = lambda fn, **_: MagicMock(result=MagicMock(return_value=fn(clickhouse)))
        context = MagicMock(partition_key=partition_key)
        context.run.run_id = "0123456789abcdef-run"
        refusal = psycopg.OperationalError(f"connection failed: FATAL:  {_DUCKGRES_REFUSAL}")
        with (
            patch("posthog.dags.events_backfill_to_duckling._resolve_duckling_target", return_value=self.TARGET),
            patch("posthog.dags.events_backfill_to_duckling.backfills_through_trino", return_value=org_on_flag),
            patch("posthog.dags.events_backfill_to_duckling.connect_backfill_catalog") as connect_catalog,
            patch("posthog.dags.events_backfill_to_duckling._get_cluster", return_value=cluster),
            patch("posthog.dags.events_backfill_to_duckling._mint_backfill_service_credential", return_value=None),
            patch(
                "posthog.dags.events_backfill_to_duckling.make_duckgres_conninfo",
                return_value=f"host={duckgres_host} dbname=ducklake",
            ),
            patch("posthog.dags.events_backfill_to_duckling.psycopg.connect", side_effect=refusal) as duckgres_connect,
            patch("posthog.dags.events_backfill_to_duckling.record_duckling_backfill_workload"),
            patch("tenacity.nap.time.sleep"),
        ):
            catalog.count_exports = lambda: len(clickhouse.inserts)
            connect_catalog.side_effect = catalog.connect
            for _ in range(runs):
                run(context, config)
        assert duckgres_connect.call_count == (runs if duckgres_refuses else 0)
        return catalog, connect_catalog

    @parameterized.expand(
        [
            (
                "events_day",
                _run_duckling_events_backfill,
                "2_2026-06-17",
                "events_team_2",
                EVENTS_TRINO_COLUMN_TYPES,
                DuckLakeDayReplacement(column="timestamp", day=date(2026, 6, 17)),
                "toString(person_mode) as person_mode",
            ),
            (
                "persons_day",
                _run_duckling_persons_backfill,
                "2_2026-06-17",
                "persons_team_2",
                PERSONS_TRINO_COLUMN_TYPES,
                DuckLakeDayReplacement(column="_timestamp", day=date(2026, 6, 17)),
                "toInt64(p.version) AS person_version",
            ),
            (
                "persons_full",
                _run_duckling_persons_backfill,
                "2",
                "persons_team_2",
                PERSONS_TRINO_COLUMN_TYPES,
                DuckLakeTableReplacement(),
                "toInt64(p.version) AS person_version",
            ),
        ]
    )
    @time_machine.travel(datetime(2026, 7, 1, tzinfo=UTC), tick=False)
    def test_registers_each_export_in_one_snapshot_under_a_new_prefix(
        self, _name, run, partition_key, table, column_types, replacement, cast_column
    ):
        clickhouse = _FakeExportClickHouse(files_per_export=2)

        catalog, connect_catalog = self._run(run, partition_key, clickhouse, DucklingBackfillConfig())

        connect_catalog.assert_called_with("org-1", canary=False, team_id=2)
        assert catalog.tables == [(table, column_types)] * 2
        assert [(t, r) for t, _, _, r in catalog.registered] == [(table, replacement)] * 2
        first, second = catalog.registered
        assert len(first[1]) == 2 and all(path.startswith("s3://bkt/backfill/") for path in first[1])
        assert all(f"/{first[2]}_" in path for path in first[1])
        assert first[2] != second[2] and not set(first[1]) & set(second[1])
        for insert, settings in clickhouse.inserts:
            assert cast_column in insert
            assert settings["output_format_parquet_string_as_string"] == 1

    @parameterized.expand(
        [
            ("existing_v2_table", False, True),
            ("new_table_opt_in", True, False),
        ]
    )
    @time_machine.travel(datetime(2026, 7, 1, tzinfo=UTC), tick=False)
    def test_v2_events_export_fails_closed_without_a_catalog_identity_proof(self, _name, config_opt_in, upgraded):
        clickhouse = _FakeExportClickHouse(files_per_export=1)
        catalog = _FakeTrinoBackfillCatalog(upgraded=upgraded)

        with patch("posthog.dags.events_backfill_to_duckling._open_catalog_conn") as open_catalog:
            with pytest.raises(DuckLakeTableLayoutError) as raised:
                self._run(
                    _run_duckling_events_backfill,
                    "2_2026-06-17",
                    clickhouse,
                    DucklingBackfillConfig(
                        events_export_source_inserted_at=config_opt_in,
                        cleanup_existing_partition_data=True,
                    ),
                    catalog,
                )

        message = str(raised.value)
        assert "Cannot verify DuckLake initial defaults for table events_team_2" in message
        assert "no immutable catalog identity" in message
        assert "catalog_*" in message
        assert "non-NULL initial default" not in message
        open_catalog.assert_not_called()
        assert clickhouse.inserts == []
        assert catalog.tables == []
        assert catalog.calls == []
        assert catalog.registered == []

    @time_machine.travel(datetime(2026, 7, 1, tzinfo=UTC), tick=False)
    def test_v2_events_export_rejects_delete_tables_before_touching_the_table(self):
        clickhouse = _FakeExportClickHouse(files_per_export=1)
        catalog = _FakeTrinoBackfillCatalog(upgraded=True)

        with pytest.raises(ValueError, match="cannot run with delete_tables"):
            self._run(
                _run_duckling_events_backfill,
                "2_2026-06-17",
                clickhouse,
                DucklingBackfillConfig(delete_tables=True, cleanup_existing_partition_data=False),
                catalog,
            )

        assert clickhouse.inserts == []
        assert catalog.tables == []
        assert catalog.calls == []
        assert catalog.registered == []

    @parameterized.expand(
        [
            (
                "partial",
                {"inserted_at": (EVENTS_TRINO_COLUMN_TYPES_V2["inserted_at"], True)},
                "missing columns required",
            ),
            (
                "wrong_type",
                {
                    "inserted_at": ("varchar", True),
                    "_source_inserted_at_version": (EVENTS_TRINO_COLUMN_TYPES_V2["_source_inserted_at_version"], True),
                },
                "wrong type or nullability",
            ),
            (
                "non_nullable",
                {
                    "inserted_at": (EVENTS_TRINO_COLUMN_TYPES_V2["inserted_at"], True),
                    "_source_inserted_at_version": (
                        EVENTS_TRINO_COLUMN_TYPES_V2["_source_inserted_at_version"],
                        False,
                    ),
                },
                "wrong type or nullability",
            ),
        ]
    )
    @time_machine.travel(datetime(2026, 7, 1, tzinfo=UTC), tick=False)
    def test_incompatible_existing_schema_refuses_before_export(self, _name, table_columns, expected_error):
        clickhouse = _FakeExportClickHouse(files_per_export=1)
        catalog = _FakeTrinoBackfillCatalog(table_columns=table_columns)

        with pytest.raises(DuckLakeTableLayoutError, match=expected_error):
            self._run(
                _run_duckling_events_backfill,
                "2_2026-06-17",
                clickhouse,
                DucklingBackfillConfig(),
                catalog,
            )

        assert clickhouse.inserts == []
        assert catalog.tables == []
        assert catalog.registered == []

    @time_machine.travel(datetime(2026, 7, 1, tzinfo=UTC), tick=False)
    def test_v1_replacement_refuses_when_table_is_upgraded_during_export(self):
        clickhouse = _FakeExportClickHouse(files_per_export=1)
        catalog = _FakeTrinoBackfillCatalog()
        clickhouse.on_export = lambda: setattr(catalog, "upgraded", True)

        with pytest.raises(ValueError, match="Rerun after the schema upgrade"):
            self._run(
                _run_duckling_events_backfill,
                "2_2026-06-17",
                clickhouse,
                DucklingBackfillConfig(cleanup_existing_partition_data=True),
                catalog,
            )

        assert len(clickhouse.inserts) == 1
        assert catalog.registered == []
        assert catalog.column_checks == [("events_team_2", frozenset(EVENTS_SOURCE_INSERTED_AT_REQUIRED_COLUMNS))] * 2

    @parameterized.expand(
        [
            ("full_rebuilds_once_then_registers", "2", True, True, ["replace", "register", "register"]),
            ("full_without_rebuild_refuses", "2", False, True, None),
            ("full_without_cleanup_refuses", "2", True, False, None),
            ("day_refuses", "2_2026-06-17", True, True, None),
        ]
    )
    @time_machine.travel(datetime(2026, 7, 1, tzinfo=UTC), tick=False)
    def test_rebuilds_a_table_with_other_column_types_only_when_the_run_replaces_the_table(
        self, _name, partition_key, rebuild, cleanup, expected_calls
    ):
        clickhouse = _FakeExportClickHouse(files_per_export=2)
        catalog = _FakeTrinoBackfillCatalog(layout_mismatch=True)
        config = DucklingBackfillConfig(rebuild_mismatched_table=rebuild, cleanup_existing_partition_data=cleanup)

        def run() -> None:
            self._run(_run_duckling_persons_backfill, partition_key, clickhouse, config, catalog)

        if expected_calls is None:
            with pytest.raises(DuckLakeTableLayoutError):
                run()
            assert "replace" not in [call[0] for call in catalog.calls]
            assert catalog.registered == []
        else:
            run()
            assert [call[0] for call in catalog.calls] == expected_calls
            assert {call[2] for call in catalog.calls if call[0] == "register"} == {DuckLakeTableReplacement()}
            assert len(catalog.registered) == 2

    @parameterized.expand(
        [
            ("too_many_files", 1, DucklingBackfillConfig(rebuild_mismatched_table=True), "more than 1"),
            (
                "no_schema_validation",
                2_000,
                DucklingBackfillConfig(rebuild_mismatched_table=True, skip_schema_validation=True),
                "needs the schema validation",
            ),
        ]
    )
    @time_machine.travel(datetime(2026, 7, 1, tzinfo=UTC), tick=False)
    def test_refuses_before_it_rebuilds_the_table(self, _name, max_files, config, message):
        catalog = _FakeTrinoBackfillCatalog(layout_mismatch=True, max_files=max_files)

        with pytest.raises(ValueError, match=message):
            self._run(_run_duckling_persons_backfill, "2", _FakeExportClickHouse(files_per_export=2), config, catalog)

        assert catalog.calls == []

    @parameterized.expand(
        [
            ("empty_day_deletes_its_rows", 0, True),
            ("append_keeps_existing_rows", 2, False),
            ("empty_append_changes_nothing", 0, False),
        ]
    )
    @time_machine.travel(datetime(2026, 7, 1, tzinfo=UTC), tick=False)
    def test_replaces_the_day_only_when_cleanup_is_on(self, _name, files_per_export, cleanup):
        clickhouse = _FakeExportClickHouse(files_per_export=files_per_export)
        day = DuckLakeDayReplacement(column="timestamp", day=date(2026, 6, 17))

        catalog, _ = self._run(
            _run_duckling_events_backfill,
            "2_2026-06-17",
            clickhouse,
            # A server profile or a Launchpad override can make ClickHouse throw for a glob that matches no files.
            DucklingBackfillConfig(
                cleanup_existing_partition_data=cleanup, clickhouse_settings={"s3_throw_on_zero_files_match": 1}
            ),
        )

        assert catalog.deleted == ([("events_team_2", day)] * 2 if cleanup and not files_per_export else [])
        assert [r for _, _, _, r in catalog.registered] == ([None] * 2 if files_per_export else [])

    @parameterized.expand(
        [
            ("events_day", _run_duckling_events_backfill, "2_2026-06-17", "toString(person_mode) as person_mode"),
            ("persons_day", _run_duckling_persons_backfill, "2_2026-06-17", "toInt64(p.version) AS person_version"),
            ("persons_full", _run_duckling_persons_backfill, "2", "toInt64(p.version) AS person_version"),
        ]
    )
    @time_machine.travel(datetime(2026, 7, 1, tzinfo=UTC), tick=False)
    def test_export_only_runs_do_not_open_the_catalog_or_register(self, _name, run, partition_key, cast_column):
        clickhouse = _FakeExportClickHouse(files_per_export=2)
        catalog = _FakeTrinoBackfillCatalog(upgraded=True)

        catalog, connect_catalog = self._run(
            run, partition_key, clickhouse, DucklingBackfillConfig(skip_ducklake_registration=True), catalog
        )

        connect_catalog.assert_not_called()
        assert catalog.tables == []
        assert catalog.registered == []
        assert len(clickhouse.inserts) == 2
        for insert, settings in clickhouse.inserts:
            assert cast_column in insert
            assert settings["output_format_parquet_string_as_string"] == 1
            if run is _run_duckling_events_backfill:
                assert "    inserted_at,\n" not in insert
                assert EVENTS_SOURCE_INSERTED_AT_MARKER_COLUMN not in insert

    @time_machine.travel(datetime(2026, 7, 1, tzinfo=UTC), tick=False)
    def test_skip_schema_validation_cannot_bypass_existing_v2_schema(self):
        clickhouse = _FakeExportClickHouse(files_per_export=1)
        catalog = _FakeTrinoBackfillCatalog(upgraded=True)

        with pytest.raises(ValueError, match="events_export_source_inserted_at requires schema validation"):
            self._run(
                _run_duckling_events_backfill,
                "2_2026-06-17",
                clickhouse,
                DucklingBackfillConfig(skip_schema_validation=True),
                catalog,
            )

        assert clickhouse.inserts == []
        assert catalog.tables == []
        assert catalog.registered == []

    @parameterized.expand(
        [
            ("events", _run_duckling_events_backfill, "2_2026-06-17"),
            ("persons", _run_duckling_persons_backfill, "2"),
        ]
    )
    @time_machine.travel(datetime(2026, 7, 1, tzinfo=UTC), tick=False)
    def test_opted_in_runs_register_through_the_canary_host(self, _name, run, partition_key):
        _, connect_catalog = self._run(
            run, partition_key, _FakeExportClickHouse(files_per_export=1), DucklingBackfillConfig(use_trino_canary=True)
        )

        connect_catalog.assert_called_with("org-1", canary=True, team_id=2)

    @parameterized.expand(
        [
            ("events_opted_in", _run_duckling_events_backfill, "2_2026-06-17", True),
            ("persons_opted_in", _run_duckling_persons_backfill, "2", True),
            ("events_refused_by_duckgres", _run_duckling_events_backfill, "2_2026-06-17", False),
            ("persons_refused_by_duckgres", _run_duckling_persons_backfill, "2", False),
        ]
    )
    @time_machine.travel(datetime(2026, 7, 1, tzinfo=UTC), tick=False)
    def test_runs_register_through_trino_when_the_org_is_not_on_the_flag(self, _name, run, partition_key, opted_in):
        catalog, connect_catalog = self._run(
            run,
            partition_key,
            _FakeExportClickHouse(files_per_export=1),
            DucklingBackfillConfig(register_through_trino=opted_in),
            org_on_flag=False,
            duckgres_refuses=not opted_in,
        )

        connect_catalog.assert_called_with("org-1", canary=False, team_id=2)
        assert catalog.registered

    @time_machine.travel(datetime(2026, 7, 1, tzinfo=UTC), tick=False)
    def test_runs_fail_when_duckgres_refuses_a_hostname_that_is_not_managed(self):
        with pytest.raises(DuckgresConnectionRefused, match="not a managed warehouse hostname"):
            self._run(
                _run_duckling_events_backfill,
                "2_2026-06-17",
                _FakeExportClickHouse(files_per_export=1),
                DucklingBackfillConfig(),
                org_on_flag=False,
                duckgres_host="10.0.0.5",
            )

    @time_machine.travel(datetime(2026, 7, 1, tzinfo=UTC), tick=False)
    def test_dry_runs_neither_export_nor_open_the_catalog(self):
        clickhouse = _FakeExportClickHouse(files_per_export=2)

        _, connect_catalog = self._run(
            _run_duckling_events_backfill, "2_2026-06-17", clickhouse, DucklingBackfillConfig(dry_run=True)
        )

        connect_catalog.assert_not_called()
        assert clickhouse.inserts == []


class _FakeHoglakeBackfillCatalog:
    def __init__(
        self,
        layout_mismatch: bool = False,
        upgraded: bool = False,
        table_columns: dict[str, tuple[str, bool]] | None = None,
    ) -> None:
        self.layout_mismatch = layout_mismatch
        self.upgraded = upgraded
        self.table_columns = dict(table_columns or {})
        self.rebuilt = False
        self.calls: list[tuple[str, str]] = []
        self.tables: list[tuple[str, dict[str, str]]] = []
        self.required_nullable_columns: list[tuple[str, frozenset[str]]] = []
        self.column_checks: list[tuple[str, frozenset[str]]] = []
        self.registered: list[
            tuple[str, str, str, str, int, DuckLakeDayReplacement | DuckLakeTableReplacement | None]
        ] = []

    @contextmanager
    def connect(self, *_args: Any, **_kwargs: Any) -> Iterator["_FakeHoglakeBackfillCatalog"]:
        yield self

    def ensure_table(
        self,
        table: str,
        columns: dict[str, str],
        *,
        drop_first: bool,
        create_if_missing: bool,
        validate: bool,
        required_nullable_columns: Collection[str] = (),
        before_drop: Callable[[], None] | None = None,
    ) -> None:
        if self.layout_mismatch and validate and not self.rebuilt:
            raise DuckLakeTableLayoutError("the table has unsigned columns")
        self.tables.append((table, dict(columns)))
        self.required_nullable_columns.append((table, frozenset(required_nullable_columns)))
        if drop_first:
            if before_drop is not None:
                before_drop()
            self.table_columns.clear()
        if create_if_missing and not self.table_columns:
            nullable = set(required_nullable_columns)
            self.table_columns = {name: (data_type, name in nullable) for name, data_type in columns.items()}

    def column_metadata(self, table: str) -> dict[str, tuple[str, bool]]:
        if self.table_columns:
            return dict(self.table_columns)
        if self.upgraded:
            return {
                column: (EVENTS_TRINO_COLUMN_TYPES_V2[column], True)
                for column in EVENTS_SOURCE_INSERTED_AT_REQUIRED_COLUMNS
            }
        return {}

    def present_columns(self, table: str, columns: Collection[str]) -> set[str]:
        self.column_checks.append((table, frozenset(columns)))
        if self.upgraded:
            return set(columns)
        return set(columns) & set(self.column_metadata(table))

    def replace_table(
        self,
        table: str,
        columns: dict[str, str],
        *,
        before_replace: Callable[[], None] | None = None,
    ) -> None:
        if before_replace is not None:
            before_replace()
        self.calls.append(("replace", table))
        self.rebuilt = True

    def register_export(
        self,
        table: str,
        *,
        location: str,
        file_prefix: str,
        import_id: str,
        expected_rows: int,
        replacement: DuckLakeDayReplacement | DuckLakeTableReplacement | None,
        before_replace: Callable[[], None] | None = None,
    ) -> int:
        if before_replace is not None:
            before_replace()
        self.calls.append(("register", table))
        self.registered.append((table, location, file_prefix, import_id, expected_rows, replacement))
        return 2


class TestBackfillThroughHoglake:
    DATA_PATH = "s3://bkt/warehouses/org-1/"
    TARGET = DucklingTarget(
        team_id=2,
        organization_id="org-1",
        bucket="bkt",
        bucket_region="us-east-1",
        backend="hoglake",
        data_path=DATA_PATH,
    )

    def _run(
        self,
        run,
        partition_key: str,
        clickhouse: _FakeExportClickHouse,
        config: DucklingBackfillConfig,
        catalog: _FakeHoglakeBackfillCatalog | None = None,
        org_on_flag: bool = True,
    ):
        catalog = catalog or _FakeHoglakeBackfillCatalog()
        cluster = MagicMock()
        cluster.any_host_by_role.side_effect = lambda fn, **_: MagicMock(result=MagicMock(return_value=fn(clickhouse)))
        context = MagicMock(partition_key=partition_key)
        context.run.run_id = "0123456789abcdef-run"
        with (
            patch("posthog.dags.events_backfill_to_duckling._resolve_duckling_target", return_value=self.TARGET),
            patch("posthog.dags.events_backfill_to_duckling.backfills_through_hoglake", return_value=org_on_flag),
            patch("posthog.dags.events_backfill_to_duckling.backfills_through_trino", return_value=True),
            patch("posthog.dags.events_backfill_to_duckling.connect_backfill_catalog") as connect_ducklake,
            patch("posthog.dags.events_backfill_to_duckling.connect_hoglake_backfill_catalog") as connect_hoglake,
            patch("posthog.dags.events_backfill_to_duckling._get_cluster", return_value=cluster),
            patch("posthog.dags.events_backfill_to_duckling.record_duckling_backfill_workload"),
            patch("posthog.dags.events_backfill_to_duckling.record_duckling_backfill_skipped") as skipped,
        ):
            connect_hoglake.side_effect = catalog.connect
            self.skipped = skipped
            try:
                run(context, config)
            finally:
                connect_ducklake.assert_not_called()
        return catalog, connect_hoglake

    @parameterized.expand(
        [
            (
                "events_day",
                _run_duckling_events_backfill,
                "2_2026-06-17",
                "events",
                EVENTS_TRINO_COLUMN_TYPES,
                "events/day=2026-06-17/",
                DuckLakeDayReplacement(column="timestamp", day=date(2026, 6, 17)),
            ),
            (
                "persons_day",
                _run_duckling_persons_backfill,
                "2_2026-06-17",
                "persons",
                PERSONS_TRINO_COLUMN_TYPES,
                "persons/day=2026-06-17/",
                DuckLakeDayReplacement(column="_timestamp", day=date(2026, 6, 17)),
            ),
            (
                "persons_full",
                _run_duckling_persons_backfill,
                "2",
                "persons",
                PERSONS_TRINO_COLUMN_TYPES,
                "persons/full/",
                DuckLakeTableReplacement(),
            ),
        ]
    )
    @time_machine.travel(datetime(2026, 7, 1, tzinfo=UTC), tick=False)
    def test_exports_under_the_team_data_path_and_registers_the_directory_without_listing(
        self, _name, run, partition_key, table, column_types, directory, replacement
    ):
        days = [(date(2026, 5, 1), 10), (date(2026, 6, 1), 7)] if directory.endswith("full/") else []
        clickhouse = _FakeExportClickHouse(files_per_export=2, days=days)

        catalog, connect_hoglake = self._run(run, partition_key, clickhouse, DucklingBackfillConfig())

        connect_hoglake.assert_called_with("org-1", canary=False, team_id=2)
        assert catalog.tables == [(table, column_types)]
        location = f"s3://bkt/warehouses/org-1/data/team_2/_ph_backfill/{directory}"
        [(registered_table, registered_location, file_prefix, import_id, expected_rows, registered_replacement)] = (
            catalog.registered
        )
        assert (registered_table, registered_location, registered_replacement) == (table, location, replacement)
        # The one INSERT wrote 2 files of 5 rows.
        assert expected_rows == 10
        assert file_prefix == f"{import_id}_" and import_id.startswith("0123456789abcdef_")
        assert len(clickhouse.inserts) == 1
        for insert, settings in clickhouse.inserts:
            assert (
                f"'https://bkt.s3.us-east-1.amazonaws.com/{location.removeprefix('s3://bkt/')}{file_prefix}" in insert
            )
            assert settings["output_format_parquet_string_as_string"] == 1
        assert clickhouse.listings == 0

    @time_machine.travel(datetime(2026, 7, 1, tzinfo=UTC), tick=False)
    def test_a_full_persons_export_runs_oldest_first_with_the_outer_ranges_open(self):
        # A bulk update puts 40M rows on the first day, which sets 8 files per day, so 32 days fit in one query.
        days = [(date(2026, 5, 1) + timedelta(days=offset), 40_000_000 if offset == 0 else 7) for offset in range(40)]
        clickhouse = _FakeExportClickHouse(files_per_export=1, days=days)

        catalog, _ = self._run(_run_duckling_persons_backfill, "2", clickhouse, DucklingBackfillConfig())

        [(_, location, file_prefix, *_, expected_rows, _replacement)] = catalog.registered
        assert expected_rows == 2 * 5
        first, second = (insert for insert, _ in clickhouse.inserts)
        for insert in (first, second):
            assert (
                "PARTITION BY concat(toString(toDate(_timestamp, 'UTC')), '_', toString(cityHash64(distinct_id) % 8))"
                in insert
            )
        # Rows that an update moves past the scan land in the last query, which runs last and has no upper bound.
        assert "p._timestamp >=" not in first
        assert "p._timestamp < toDateTime('2026-06-02', 'UTC')" in first
        assert "p._timestamp >= toDateTime('2026-06-02', 'UTC')" in second
        assert "p._timestamp <" not in second
        assert f"/full/{file_prefix}0000_{{_partition_id}}.parquet" in first
        assert f"/full/{file_prefix}0001_{{_partition_id}}.parquet" in second

    @parameterized.expand(
        [
            ("events", _run_duckling_events_backfill, "toDate(timestamp, 'UTC') = '2026-06-17'"),
            ("persons", _run_duckling_persons_backfill, "toDate(p._timestamp, 'UTC') = '2026-06-17'"),
        ]
    )
    @time_machine.travel(datetime(2026, 7, 1, tzinfo=UTC), tick=False)
    def test_a_daily_export_selects_the_utc_day_of_the_partition(self, _name, run, predicate):
        clickhouse = _FakeExportClickHouse(files_per_export=1)

        self._run(run, "2_2026-06-17", clickhouse, DucklingBackfillConfig())

        assert predicate in clickhouse.inserts[0][0]

    @parameterized.expand([("new_table_opt_in", True, False), ("existing_v2_derived", False, True)])
    @time_machine.travel(datetime(2026, 7, 1, tzinfo=UTC), tick=False)
    def test_v2_events_export_uses_source_marker_columns(self, _name, config_opt_in, upgraded):
        clickhouse = _FakeExportClickHouse(files_per_export=1)
        catalog = _FakeHoglakeBackfillCatalog(upgraded=upgraded)

        catalog, _ = self._run(
            _run_duckling_events_backfill,
            "2_2026-06-17",
            clickhouse,
            DucklingBackfillConfig(events_export_source_inserted_at=config_opt_in),
            catalog,
        )

        assert catalog.tables == [("events", EVENTS_TRINO_COLUMN_TYPES_V2)]
        assert catalog.required_nullable_columns == [("events", frozenset(EVENTS_SOURCE_INSERTED_AT_REQUIRED_COLUMNS))]
        assert catalog.column_checks == []
        [(insert, _settings)] = clickhouse.inserts
        assert "    inserted_at,\n" in insert
        assert "    toInt16(1) as _source_inserted_at_version,\n" in insert
        assert "now64(6) as _inserted_at" in insert
        assert "throwIf(" in insert and "source_part_proof" in insert
        assert "p.max_time >= toDateTime('2026-06-17 00:00:00', 'UTC')" in insert
        assert "p.min_time < toDateTime('2026-06-18 00:00:00', 'UTC')" in insert

    @parameterized.expand(
        [
            ("unproven", "source_unproven", "no matching active part metadata"),
            ("merged", "source_merged", "produced by a merge"),
        ]
    )
    @time_machine.travel(datetime(2026, 7, 1, tzinfo=UTC), tick=False)
    def test_v2_events_export_refuses_unproven_source_before_touching_the_table(
        self, _name, source_field, expected_error
    ):
        clickhouse = _FakeExportClickHouse(files_per_export=1)
        setattr(clickhouse, source_field, 1)
        catalog = _FakeHoglakeBackfillCatalog(upgraded=True)

        with pytest.raises(ValueError, match=expected_error):
            self._run(
                _run_duckling_events_backfill,
                "2_2026-06-17",
                clickhouse,
                DucklingBackfillConfig(delete_tables=False, cleanup_existing_partition_data=False),
                catalog,
            )

        assert clickhouse.inserts == []
        assert catalog.tables == []
        assert catalog.calls == []
        assert catalog.registered == []

    @time_machine.travel(datetime(2026, 7, 1, tzinfo=UTC), tick=False)
    def test_repeated_days_and_retries_derive_v2_and_reuse_the_hoglake_table_without_rebuilding(self):
        catalog = _FakeHoglakeBackfillCatalog()

        for index, partition_key in enumerate(("2_2026-06-17", "2_2026-06-17", "2_2026-06-18")):
            clickhouse = _FakeExportClickHouse(files_per_export=1)
            catalog, _ = self._run(
                _run_duckling_events_backfill,
                partition_key,
                clickhouse,
                DucklingBackfillConfig(events_export_source_inserted_at=index == 0),
                catalog,
            )

        assert catalog.tables == [("events", EVENTS_TRINO_COLUMN_TYPES_V2)] * 3
        assert [call[0] for call in catalog.calls] == ["register", "register", "register"]

    @parameterized.expand(
        [
            (
                "partial",
                {"inserted_at": (EVENTS_TRINO_COLUMN_TYPES_V2["inserted_at"], True)},
                "missing columns required",
            ),
            (
                "wrong_type",
                {
                    "inserted_at": ("varchar", True),
                    "_source_inserted_at_version": (EVENTS_TRINO_COLUMN_TYPES_V2["_source_inserted_at_version"], True),
                },
                "wrong type or nullability",
            ),
            (
                "non_nullable",
                {
                    "inserted_at": (EVENTS_TRINO_COLUMN_TYPES_V2["inserted_at"], True),
                    "_source_inserted_at_version": (
                        EVENTS_TRINO_COLUMN_TYPES_V2["_source_inserted_at_version"],
                        False,
                    ),
                },
                "wrong type or nullability",
            ),
        ]
    )
    @time_machine.travel(datetime(2026, 7, 1, tzinfo=UTC), tick=False)
    def test_incompatible_existing_schema_refuses_before_export(self, _name, table_columns, expected_error):
        clickhouse = _FakeExportClickHouse(files_per_export=1)
        catalog = _FakeHoglakeBackfillCatalog(table_columns=table_columns)

        with pytest.raises(DuckLakeTableLayoutError, match=expected_error):
            self._run(
                _run_duckling_events_backfill,
                "2_2026-06-17",
                clickhouse,
                DucklingBackfillConfig(),
                catalog,
            )

        assert clickhouse.inserts == []
        assert catalog.tables == []
        assert catalog.registered == []

    @time_machine.travel(datetime(2026, 7, 1, tzinfo=UTC), tick=False)
    def test_delete_tables_is_rejected_for_v2_before_touching_the_table(self):
        clickhouse = _FakeExportClickHouse(files_per_export=1)
        catalog = _FakeHoglakeBackfillCatalog(upgraded=True)

        with pytest.raises(ValueError, match="cannot run with delete_tables"):
            self._run(
                _run_duckling_events_backfill,
                "2_2026-06-17",
                clickhouse,
                DucklingBackfillConfig(delete_tables=True, cleanup_existing_partition_data=False),
                catalog,
            )

        assert clickhouse.inserts == []
        assert catalog.tables == []
        assert catalog.calls == []
        assert catalog.registered == []

    @time_machine.travel(datetime(2026, 7, 1, tzinfo=UTC), tick=False)
    def test_v1_replacement_refuses_when_table_is_upgraded_during_export(self):
        clickhouse = _FakeExportClickHouse(files_per_export=1)
        catalog = _FakeHoglakeBackfillCatalog()
        clickhouse.on_export = lambda: setattr(catalog, "upgraded", True)

        with pytest.raises(ValueError, match="Rerun after the schema upgrade"):
            self._run(
                _run_duckling_events_backfill,
                "2_2026-06-17",
                clickhouse,
                DucklingBackfillConfig(cleanup_existing_partition_data=True),
                catalog,
            )

        assert len(clickhouse.inserts) == 1
        assert catalog.registered == []
        assert catalog.column_checks == [("events", frozenset(EVENTS_SOURCE_INSERTED_AT_REQUIRED_COLUMNS))] * 2

    @parameterized.expand(
        [
            ("with_the_flag", True, False),
            ("with_the_run_override", False, True),
        ]
    )
    @time_machine.travel(datetime(2026, 7, 1, tzinfo=UTC), tick=False)
    def test_registers_through_hoglake_with_the_flag_or_the_run_override(self, _name, org_on_flag, override):
        catalog, _ = self._run(
            _run_duckling_events_backfill,
            "2_2026-06-17",
            _FakeExportClickHouse(files_per_export=1),
            DucklingBackfillConfig(register_through_hoglake=override),
            org_on_flag=org_on_flag,
        )

        assert len(catalog.registered) == 1
        self.skipped.assert_not_called()

    @parameterized.expand(
        [
            ("events", _run_duckling_events_backfill, "2_2026-06-17", "events"),
            ("persons", _run_duckling_persons_backfill, "2", "persons"),
        ]
    )
    @time_machine.travel(datetime(2026, 7, 1, tzinfo=UTC), tick=False)
    def test_fails_before_exporting_when_a_hoglake_warehouse_is_not_enabled(self, _name, run, partition_key, dataset):
        clickhouse = _FakeExportClickHouse(files_per_export=1)
        catalog = _FakeHoglakeBackfillCatalog()

        with pytest.raises(HoglakeBackfillNotEnabled, match="register_through_hoglake"):
            self._run(run, partition_key, clickhouse, DucklingBackfillConfig(), catalog, org_on_flag=False)

        assert clickhouse.inserts == [] and catalog.calls == [] and catalog.tables == []
        self.skipped.assert_called_once_with(team_id=2, dataset=dataset, reason=HOGLAKE_NOT_ENABLED_REASON)

    @time_machine.travel(datetime(2026, 7, 1, tzinfo=UTC), tick=False)
    def test_a_day_without_files_still_ends_the_day_and_a_run_without_cleanup_appends(self):
        day = DuckLakeDayReplacement(column="timestamp", day=date(2026, 6, 17))

        emptied, _ = self._run(
            _run_duckling_events_backfill,
            "2_2026-06-17",
            _FakeExportClickHouse(files_per_export=0),
            DucklingBackfillConfig(),
        )
        appended, _ = self._run(
            _run_duckling_events_backfill,
            "2_2026-06-17",
            _FakeExportClickHouse(files_per_export=0),
            DucklingBackfillConfig(cleanup_existing_partition_data=False),
        )

        assert [r for *_, r in emptied.registered] == [day]
        assert [r for *_, r in appended.registered] == [None]
        assert [rows for *_, rows, _ in emptied.registered + appended.registered] == [0, 0]

    @time_machine.travel(datetime(2026, 7, 1, tzinfo=UTC), tick=False)
    def test_fails_before_registering_when_clickhouse_reports_no_written_rows(self):
        catalog = _FakeHoglakeBackfillCatalog()

        with pytest.raises(ValueError, match="did not report the rows"):
            self._run(
                _run_duckling_events_backfill,
                "2_2026-06-17",
                _FakeExportClickHouse(files_per_export=1, reports_rows=False),
                DucklingBackfillConfig(),
                catalog,
            )

        assert catalog.registered == []

    @time_machine.travel(datetime(2026, 7, 1, tzinfo=UTC), tick=False)
    def test_rebuilds_a_mismatched_table_after_the_export_and_before_the_registration(self):
        catalog = _FakeHoglakeBackfillCatalog(layout_mismatch=True)

        self._run(
            _run_duckling_persons_backfill,
            "2",
            _FakeExportClickHouse(files_per_export=2),
            DucklingBackfillConfig(rebuild_mismatched_table=True),
            catalog,
        )

        assert catalog.calls == [("replace", "persons"), ("register", "persons")]

    @parameterized.expand(
        [
            ("events", _run_duckling_events_backfill, "2_2026-06-17"),
            ("persons", _run_duckling_persons_backfill, "2"),
        ]
    )
    @time_machine.travel(datetime(2026, 7, 1, tzinfo=UTC), tick=False)
    def test_export_only_runs_do_not_open_the_catalog_or_register(self, _name, run, partition_key):
        clickhouse = _FakeExportClickHouse(files_per_export=1, days=[(date(2026, 5, 1), 10)])
        catalog = _FakeHoglakeBackfillCatalog(upgraded=True)

        catalog, connect_hoglake = self._run(
            run, partition_key, clickhouse, DucklingBackfillConfig(skip_ducklake_registration=True), catalog
        )

        connect_hoglake.assert_not_called()
        assert catalog.tables == []
        assert catalog.registered == []
        assert "/warehouses/org-1/data/team_2/_ph_backfill/" in clickhouse.inserts[0][0]
        if run is _run_duckling_events_backfill:
            assert "    inserted_at,\n" not in clickhouse.inserts[0][0]
            assert EVENTS_SOURCE_INSERTED_AT_MARKER_COLUMN not in clickhouse.inserts[0][0]


class TestHoglakeFullExportPlan:
    def test_lists_the_utc_days_with_their_rows(self):
        client = MagicMock()
        client.execute.return_value = [(date(2026, 5, 1), 3), (date(2026, 5, 9), 40_000_000)]

        days = hoglake_days_with_rows(client, "person", "_timestamp", "team_id = 2", {})

        assert days == [HoglakeDay(day=date(2026, 5, 1), rows=3), HoglakeDay(day=date(2026, 5, 9), rows=40_000_000)]

    @parameterized.expand(
        [
            ("no_rows", 0, 0, 1, 1),
            ("five_quiet_years", 1826, 100, 1, 8),
            ("one_bulk_update_day", 40, 40_000_000, 8, 2),
            ("bulk_update_day_in_a_long_history", 2000, 40_000_000, 4, 32),
        ]
    )
    def test_covers_every_timestamp_within_the_writer_and_file_limits(
        self, _name, day_count, busiest_day_rows, files_per_day, query_count
    ):
        days = [
            HoglakeDay(day=date(2020, 1, 1) + timedelta(days=offset), rows=busiest_day_rows if offset == 0 else 7)
            for offset in range(day_count)
        ]

        plan = plan_hoglake_full_export(DucklingBackfillConfig(), days)

        assert (plan.files_per_day, len(plan.queries)) == (files_per_day, query_count)
        assert plan.queries[0].start is None and plan.queries[-1].end is None
        assert all(earlier.end == later.start for earlier, later in itertools.pairwise(plan.queries))
        assert sum(query.days for query in plan.queries) == day_count
        assert max(query.days for query in plan.queries) * plan.files_per_day <= HOGLAKE_FULL_EXPORT_MAX_WRITERS
        assert (day_count + HOGLAKE_FULL_EXPORT_SLACK_DAYS) * plan.files_per_day <= HOGLAKE_ADD_FILES_MAX_FILES

    def test_refuses_an_export_with_more_days_than_add_files_registers(self):
        days = [HoglakeDay(day=date(1990, 1, 1) + timedelta(days=offset), rows=1) for offset in range(10_000)]

        with pytest.raises(ValueError, match="more files than add_files registers"):
            plan_hoglake_full_export(DucklingBackfillConfig(), days)


class TestSchedulableBackfillTeamMemberships:
    @staticmethod
    def _membership(team_id: int, organization_id: str) -> ManagedWarehouseTeamMembership:
        return ManagedWarehouseTeamMembership(
            team_id=team_id,
            organization_id=organization_id,
            schema_name=f"schema_{team_id}",
            enabled=True,
            backfill_enabled=True,
            table_names=ManagedWarehouseTableNames(
                events_table="events", persons_table="persons", data_imports_schema="posthog_data_imports"
            ),
            earliest_event_date=None,
        )

    @parameterized.expand(
        [
            ("ducklake", "ducklake", False, None, None),
            ("hoglake_with_the_flag", "hoglake", True, None, None),
            ("hoglake_without_the_flag", "hoglake", False, None, HOGLAKE_NOT_ENABLED_REASON),
            # A run could not route a team whose backend is unknown, so its days wait for a later tick.
            (
                "backend_unknown",
                CPUnavailableError("control plane down"),
                False,
                "shared-warehouses",
                BACKEND_UNKNOWN_REASON,
            ),
            (
                "backend_unknown_per_org_ducklake_bucket",
                CPUnavailableError("down"),
                False,
                "posthog-duckling-abc",
                None,
            ),
        ]
    )
    def test_keeps_a_team_only_when_a_run_can_back_it_up(self, _name, backend, flag, stored_bucket, skip_reason):
        memberships = [self._membership(1, "org-a"), self._membership(2, "org-a")]

        with (
            patch("posthog.dags.events_backfill_to_duckling.get_cached_trino_backend", return_value=None),
            patch(
                "posthog.dags.events_backfill_to_duckling.get_trino_backend",
                side_effect=backend if isinstance(backend, Exception) else None,
                return_value=None if isinstance(backend, Exception) else backend,
            ) as get_backend,
            patch(
                "posthog.dags.events_backfill_to_duckling.get_stored_bucket_config",
                return_value=SimpleNamespace(bucket=stored_bucket),
            ),
            patch(
                "posthog.dags.events_backfill_to_duckling.backfills_through_hoglake", return_value=flag
            ) as flag_lookup,
            patch("posthog.dags.events_backfill_to_duckling.record_duckling_backfill_skipped") as skipped,
        ):
            kept = schedulable_backfill_team_memberships(memberships, dataset="events")

        assert kept == (memberships if skip_reason is None else [])
        assert get_backend.call_count == 1 and get_backend.call_args.kwargs == {"use_cache": True}
        assert skipped.call_count == (0 if skip_reason is None else 2)
        if skip_reason is not None:
            assert skipped.call_args.kwargs == {"team_id": 2, "dataset": "events", "reason": skip_reason}
        assert flag_lookup.call_count <= 1

    def test_stops_asking_remote_services_once_the_tick_budget_is_spent(self):
        memberships = [
            self._membership(1, "org-cached"),
            self._membership(2, "org-new"),
            self._membership(3, "org-hoglake"),
        ]
        cached = {"org-cached": "ducklake", "org-hoglake": "hoglake"}

        with (
            patch("posthog.dags.events_backfill_to_duckling.SENSOR_BACKEND_LOOKUP_BUDGET_SECONDS", 0.0),
            patch(
                "posthog.dags.events_backfill_to_duckling.get_cached_trino_backend",
                side_effect=lambda org: cached.get(org),
            ),
            patch("posthog.dags.events_backfill_to_duckling.get_trino_backend") as get_backend,
            patch("posthog.dags.events_backfill_to_duckling.backfills_through_hoglake") as flag_lookup,
            patch(
                "posthog.dags.events_backfill_to_duckling.get_stored_bucket_config",
                return_value=SimpleNamespace(bucket="shared-warehouses"),
            ),
            patch("posthog.dags.events_backfill_to_duckling.record_duckling_backfill_skipped") as skipped,
        ):
            kept = schedulable_backfill_team_memberships(memberships, dataset="events")

        assert kept == [memberships[0]]
        get_backend.assert_not_called()
        flag_lookup.assert_not_called()
        assert [call.kwargs["reason"] for call in skipped.call_args_list] == [
            BACKEND_UNKNOWN_REASON,
            HOGLAKE_FLAG_DEFERRED_REASON,
        ]

    def test_the_events_daily_sensor_creates_no_partitions_for_a_hoglake_team_without_the_flag(self):
        from dagster import DagsterInstance, build_sensor_context

        memberships = [self._membership(1, "org-hoglake"), self._membership(2, "org-ducklake")]
        with (
            patch("posthog.dags.events_backfill_to_duckling.timezone") as mock_tz,
            patch(
                "posthog.dags.events_backfill_to_duckling.list_enabled_backfill_team_memberships",
                return_value=memberships,
            ),
            patch("posthog.dags.events_backfill_to_duckling.get_cached_trino_backend", return_value=None),
            patch(
                "posthog.dags.events_backfill_to_duckling.get_trino_backend",
                side_effect=lambda org, **_: "hoglake" if org == "org-hoglake" else "ducklake",
            ),
            patch("posthog.dags.events_backfill_to_duckling.backfills_through_hoglake", return_value=False),
            patch("posthog.dags.events_backfill_to_duckling.record_duckling_backfill_skipped"),
        ):
            mock_tz.now.return_value = datetime(2020, 3, 10, 12, 0, 0)
            result = duckling_events_daily_backfill_sensor(build_sensor_context(instance=DagsterInstance.ephemeral()))

        assert isinstance(result, SensorResult)
        keys = [request.partition_key or "" for request in result.run_requests or []]
        assert keys and all(key.startswith("2_") for key in keys)
        assert not any(
            key.startswith("1_")
            for request in result.dynamic_partitions_requests or []
            for key in getattr(request, "partition_keys", None) or []
        )


# The Trino column type that DuckLake reads back from the Parquet type ClickHouse writes for a ClickHouse type.
TRINO_TYPE_OF_CLICKHOUSE_TYPE = {
    "String": "varchar",
    "Int64": "bigint",
    "Int16": "smallint",
    "Bool": "boolean",
    "DateTime64(6)": "timestamp(6) with time zone",
    "DateTime64(6, 'UTC')": "timestamp(6) with time zone",
    "Nullable(DateTime64(6, 'UTC'))": "timestamp(6) with time zone",
}
EVENTS_SOURCE = (
    "generateRandom('uuid UUID, event String, properties String, timestamp DateTime64(6, ''UTC''), team_id Int64, "
    "distinct_id String, elements_chain String, created_at DateTime64(6, ''UTC''), person_id UUID, "
    "person_created_at DateTime64(3), person_properties String, group0_properties String, group1_properties String, "
    "group2_properties String, group3_properties String, group4_properties String, group0_created_at DateTime64(3), "
    "group1_created_at DateTime64(3), group2_created_at DateTime64(3), group3_created_at DateTime64(3), "
    "group4_created_at DateTime64(3), person_mode Enum8(''full'' = 0, ''propertyless'' = 1, ''force_upgrade'' = 2), "
    "historical_migration Bool, inserted_at Nullable(DateTime64(6, ''UTC''))')"
)
PERSONS_SOURCE = (
    "generateRandom('id UUID, created_at DateTime64(3), team_id Int64, properties String, is_identified Int8, "
    "version UInt64, _timestamp DateTime') AS p "
    "CROSS JOIN generateRandom('team_id Int64, distinct_id String, person_id UUID, version Int64') AS pd"
)


def _selected_column_names(columns: str) -> list[str]:
    return [
        re.split(r"\s+as\s+", line.strip().rstrip(","), flags=re.IGNORECASE)[-1]
        for line in columns.strip().splitlines()
    ]


class TestTrinoExportColumnTypes:
    @parameterized.expand(
        [
            ("events", EVENTS_TRINO_COLUMNS, EVENTS_TRINO_COLUMN_TYPES),
            ("events_v2", EVENTS_TRINO_COLUMNS_V2, EVENTS_TRINO_COLUMN_TYPES_V2),
            ("persons", PERSONS_TRINO_COLUMNS, PERSONS_TRINO_COLUMN_TYPES),
        ]
    )
    def test_column_types_follow_the_export_column_order(self, _name, columns, column_types):
        assert list(column_types) == _selected_column_names(columns)

    @parameterized.expand(
        [
            ("events", f"SELECT {EVENTS_TRINO_COLUMNS} FROM {EVENTS_SOURCE}", EVENTS_TRINO_COLUMN_TYPES),
            ("events_v2", f"SELECT {EVENTS_TRINO_COLUMNS_V2} FROM {EVENTS_SOURCE}", EVENTS_TRINO_COLUMN_TYPES_V2),
            ("persons", f"SELECT {PERSONS_TRINO_COLUMNS} FROM {PERSONS_SOURCE}", PERSONS_TRINO_COLUMN_TYPES),
        ]
    )
    def test_export_writes_the_types_of_the_trino_table(self, _name, select, column_types):
        with get_client_from_pool() as client:
            described = client.execute(f"DESCRIBE ({select})")

        exported = {str(row[0]): TRINO_TYPE_OF_CLICKHOUSE_TYPE.get(str(row[1]), str(row[1])) for row in described}
        assert list(exported.items()) == list(column_types.items())
