from contextlib import contextmanager
from typing import Any

import pytest
from unittest.mock import MagicMock, patch

from django.db import connection
from django.test.utils import CaptureQueriesContext

import psycopg.errors
from parameterized import parameterized

from posthog.models import Organization, Team

from products.warehouse_sources.backend.models.external_data_source import ExternalDataSource
from products.warehouse_sources.backend.temporal.data_imports.cdc.target import (
    CDCTarget,
    cleanup_resources_for_source,
    read_cdc_config,
)
from products.warehouse_sources.backend.temporal.data_imports.cdc.types import CDCLag
from products.warehouse_sources.backend.temporal.data_imports.sources.postgres.cdc.adapter import (
    ManagedPublicationMissingError,
    PostgresCDCAdapter,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.postgres.source import PostgresSource
from products.warehouse_sources.backend.types import ExternalDataSourceType

_ADAPTER = "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.cdc.adapter"
_POSTGRES = "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.postgres"

SOURCE_ID = "019ef4e8-3bfd-0000-63c8-31abf0d57db8"
TEAM_ID = 7
CONNECTION_INPUTS = {
    "host": "db.example.com",
    "port": 5432,
    "database": "app",
    "user": "user",
    "password": "pass",
    "schema": "public",
}
CDC_SETTINGS = {
    "cdc_enabled": True,
    "cdc_management_mode": "posthog",
    "cdc_slot_name": "posthog_slot",
    "cdc_publication_name": "posthog_pub",
}


def _target() -> CDCTarget:
    return CDCTarget(
        source_id=SOURCE_ID,
        source_type=ExternalDataSourceType.POSTGRES,
        team_id=TEAM_ID,
        config=PostgresSource().parse_config(CONNECTION_INPUTS),
        require_ssl=True,
        cdc_settings=CDC_SETTINGS,
    )


@contextmanager
def _source_database(conn: MagicMock):
    """Opens a real connection from the target, answered by `conn` instead of a server."""

    @contextmanager
    def fake_tunnel(self, config, team_id=None, source_type=None):
        yield (config.host, config.port)

    with (
        patch.object(PostgresSource, "with_ssh_tunnel", fake_tunnel),
        patch(f"{_POSTGRES}._connect_to_postgres", return_value=conn) as mock_connect,
    ):
        yield mock_connect


def _validate_prerequisites(adapter: PostgresCDCAdapter, target: CDCTarget) -> Any:
    with patch(
        "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.cdc.prerequisite_validator.validate_cdc_prerequisites",
        return_value=[],
    ) as mock_validate:
        adapter.validate_prerequisites(target, management_mode="posthog", tables=[], schema="public", setup={})
    return mock_validate.call_args.kwargs["publication_name"]


def _recreate_missing_publication(adapter: PostgresCDCAdapter, target: CDCTarget) -> Any:
    with (
        patch(
            f"{_ADAPTER}.add_table_to_publication",
            side_effect=[psycopg.errors.UndefinedObject("publication does not exist"), None],
        ),
        patch(f"{_ADAPTER}.create_publication") as mock_create,
    ):
        adapter.add_table(target, "public", "orders", ["public.orders"])
    return mock_create.call_args.args[1]


# (case name, call, expected result). Each runs the adapter call against a target with only the
# server replaced, so a model read anywhere on the path fails the zero-query check.
NO_ORM_CASES: list[tuple[str, Any, Any]] = [
    ("validate_prerequisites", _validate_prerequisites, "posthog_pub_019ef4e83bfd"),
    (
        "setup_resources",
        lambda adapter, target: adapter.setup_resources(target, {"cdc_management_mode": "posthog"}),
        (
            {
                "cdc_management_mode": "posthog",
                "cdc_slot_name": "posthog_019ef4e83bfd",
                "cdc_publication_name": "posthog_pub_019ef4e83bfd",
                "cdc_consistent_point": "0/AA",
            },
            None,
        ),
    ),
    ("cleanup_resources", lambda adapter, target: adapter.cleanup_resources(target), None),
    (
        "get_status",
        lambda adapter, target: adapter.get_status(target),
        {
            "slot_name": "posthog_slot",
            "publication_name": "posthog_pub",
            "slot_exists": False,
            "publication_exists": False,
            "lag_bytes": 7,
            "published_tables": [],
        },
    ),
    (
        "recreate_stream",
        lambda adapter, target: adapter.recreate_stream(target, tables=["public.orders"]),
        {"cdc_consistent_point": "0/AA"},
    ),
    ("add_table_recreates_missing_publication", _recreate_missing_publication, "posthog_pub"),
    ("remove_table", lambda adapter, target: adapter.remove_table(target, "public", "orders"), None),
    (
        "management_connection_and_stream_reads",
        lambda adapter, target: _stream_reads(adapter, target),
        (False, CDCLag(behind_bytes=7, retention_cap_mb=None)),
    ),
]


def _stream_reads(adapter: PostgresCDCAdapter, target: CDCTarget) -> tuple[bool, Any]:
    with adapter.management_connection(target) as conn:
        with patch(f"{_ADAPTER}.client_side_deadline"):
            return adapter.stream_exists(conn, target), adapter.get_lag(conn, target)


@pytest.mark.django_db
class TestPostgresCDCAdapterWithTarget:
    @parameterized.expand(NO_ORM_CASES)
    def test_runs_without_reading_the_database(self, _name: str, call: Any, expected: Any) -> None:
        with (
            _source_database(MagicMock()) as mock_connect,
            patch(f"{_ADAPTER}.slot_exists", return_value=False),
            patch(f"{_ADAPTER}.publication_exists", return_value=False),
            patch(f"{_ADAPTER}.get_slot_lag_bytes", return_value=7),
            patch(f"{_ADAPTER}.get_max_slot_wal_keep_size_mb", return_value=None),
            patch(f"{_ADAPTER}.create_slot", return_value="0/AA"),
            patch(f"{_ADAPTER}.create_slot_and_publication", return_value="0/AA"),
            patch(f"{_ADAPTER}.create_publication"),
            patch(f"{_ADAPTER}.drop_slot"),
            patch(f"{_ADAPTER}.drop_slot_and_publication"),
            patch(f"{_ADAPTER}.add_table_to_publication"),
            patch(f"{_ADAPTER}.remove_table_from_publication"),
        ):
            with CaptureQueriesContext(connection) as queries:
                result = call(PostgresCDCAdapter(), _target())

        assert len(queries) == 0, [query["sql"] for query in queries]
        assert result == expected
        assert mock_connect.call_args.kwargs["host"] == "db.example.com"
        assert mock_connect.call_args.kwargs["require_ssl"] is True
        assert mock_connect.call_args.kwargs["team_id"] == TEAM_ID

    @parameterized.expand(
        [
            ("only_the_new_table", ["public.orders"], None),
            ("no_active_table", [], None),
            ("another_table_streams", ["public.orders", "public.users"], ManagedPublicationMissingError),
        ]
    )
    def test_add_table_recreates_a_missing_publication_only_when_no_other_table_streams(
        self, _name: str, active_cdc_tables: list[str], expected_error: type[Exception] | None
    ) -> None:
        with (
            _source_database(MagicMock()),
            patch(
                f"{_ADAPTER}.add_table_to_publication",
                side_effect=[psycopg.errors.UndefinedObject("publication does not exist"), None],
            ),
            patch(f"{_ADAPTER}.publication_exists", return_value=False),
            patch(f"{_ADAPTER}.create_publication") as mock_create,
        ):
            if expected_error is None:
                PostgresCDCAdapter().add_table(_target(), "public", "orders", active_cdc_tables)
                mock_create.assert_called_once()
            else:
                with pytest.raises(expected_error):
                    PostgresCDCAdapter().add_table(_target(), "public", "orders", active_cdc_tables)
                mock_create.assert_not_called()

    @parameterized.expand(
        [
            ("posthog_managed", CDC_SETTINGS, True),
            ("self_managed", {**CDC_SETTINGS, "cdc_management_mode": "self_managed"}, False),
            ("no_publication", {**CDC_SETTINGS, "cdc_publication_name": ""}, False),
        ]
    )
    def test_manages_capture_set_reads_only_the_settings(
        self, _name: str, cdc_settings: dict[str, Any], expected: bool
    ) -> None:
        with CaptureQueriesContext(connection) as queries:
            assert PostgresCDCAdapter().manages_capture_set(cdc_settings) is expected
        assert len(queries) == 0


@pytest.mark.django_db
class TestResolveTarget:
    def _source(self, job_inputs: dict[str, Any]) -> ExternalDataSource:
        team = Team.objects.create(organization=Organization.objects.create(name="org"))
        return ExternalDataSource.objects.create(
            team=team, source_type=ExternalDataSourceType.POSTGRES, job_inputs=job_inputs
        )

    @parameterized.expand(
        [
            ("schema_set", " analytics ", "analytics"),
            ("schema_blank", "  ", "public"),
            ("schema_missing", None, "public"),
        ]
    )
    def test_reads_connection_cdc_settings_and_default_schema(
        self, _name: str, schema: str | None, expected_schema: str
    ) -> None:
        inputs: dict[str, Any] = {**CONNECTION_INPUTS, **CDC_SETTINGS}
        if schema is None:
            inputs.pop("schema")
        else:
            inputs["schema"] = schema
        source = self._source(inputs)

        target = PostgresCDCAdapter().resolve_target(source)

        assert target.source_id == str(source.id)
        assert target.source_type == ExternalDataSourceType.POSTGRES
        assert target.team_id == source.team_id
        assert target.config.host == "db.example.com"
        assert target.config.password == "pass"
        assert dict(target.cdc_settings) == CDC_SETTINGS
        assert target.default_schema == expected_schema
        assert "pass" not in repr(target)

    def test_cdc_config_reads_no_credentials(self) -> None:
        # Only the settings are stored, so a read of the connection fields would fail.
        source = self._source({"host": "db.example.com", **CDC_SETTINGS})

        cdc_config = read_cdc_config(PostgresCDCAdapter(), source)

        assert cdc_config.enabled is True
        assert cdc_config.slot_name == "posthog_slot"

    def test_cleanup_stays_best_effort_when_the_connection_config_is_unreadable(self) -> None:
        source = self._source({"host": "db.example.com", **CDC_SETTINGS})

        with patch.object(PostgresCDCAdapter, "cleanup_resources") as mock_cleanup:
            cleanup_resources_for_source(PostgresCDCAdapter(), source)

        mock_cleanup.assert_not_called()
