from contextlib import contextmanager
from typing import Any

import pytest
from unittest.mock import MagicMock, patch

from django.db import connection
from django.test.utils import CaptureQueriesContext

import psycopg.errors
from parameterized import parameterized

from posthog.models import Organization, Team

from products.warehouse_sources.backend.connector_gateway.cdc import cleanup_cdc_resources, setup_cdc_resources
from products.warehouse_sources.backend.connector_gateway.executor import LocalExecutor
from products.warehouse_sources.backend.models.external_data_source import ExternalDataSource
from products.warehouse_sources.backend.temporal.data_imports.cdc.adapters import CDCUnsupportedSourceTypeError
from products.warehouse_sources.backend.temporal.data_imports.sources.postgres.cdc.adapter import (
    ManagedPublicationMissingError,
    PostgresCDCAdapter,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.postgres.cdc.config import PostgresCDCTarget
from products.warehouse_sources.backend.temporal.data_imports.sources.postgres.cdc.slot_manager import (
    resolve_cdc_target,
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
CONFIG = PostgresSource().parse_config(CONNECTION_INPUTS)
CDC_SETTINGS = {
    "cdc_enabled": True,
    "cdc_management_mode": "posthog",
    "cdc_slot_name": "posthog_slot",
    "cdc_publication_name": "posthog_pub",
}


def _target(**overrides: Any) -> PostgresCDCTarget:
    values: dict[str, Any] = {
        "source_id": SOURCE_ID,
        "team_id": TEAM_ID,
        "config": CONFIG,
        "require_ssl": True,
        "cdc_settings": CDC_SETTINGS,
        "default_schema": "public",
        **overrides,
    }
    return PostgresCDCTarget(**values)


# (case name, executor method, executor kwargs, adapter method, expected adapter args, expected adapter kwargs)
DELEGATION_CASES: list[tuple[str, str, dict[str, Any], str, tuple[Any, ...], dict[str, Any]]] = [
    (
        "check_prerequisites_for_existing_source",
        "cdc_check_prerequisites",
        {
            "management_mode": "self_managed",
            "tables": ["public.orders"],
            "setup": {"cdc_publication_name": "customer_pub"},
            "require_ssl": False,
            "source_id": SOURCE_ID,
            "schema": "analytics",
        },
        "validate_prerequisites",
        (_target(require_ssl=False, cdc_settings={}),),
        {
            "management_mode": "self_managed",
            "tables": ["public.orders"],
            "schema": "analytics",
            "setup": {"cdc_publication_name": "customer_pub"},
        },
    ),
    (
        "get_status",
        "cdc_get_status",
        {"source_id": SOURCE_ID, "cdc_settings": CDC_SETTINGS, "require_ssl": True},
        "get_status",
        (_target(),),
        {},
    ),
    (
        "setup_resources",
        "cdc_setup_resources",
        {"source_id": SOURCE_ID, "setup": {"cdc_management_mode": "posthog"}, "require_ssl": False},
        "setup_resources",
        (_target(require_ssl=False, cdc_settings={}), {"cdc_management_mode": "posthog"}),
        {},
    ),
    (
        "cleanup_resources",
        "cdc_cleanup_resources",
        {"source_id": SOURCE_ID, "cdc_settings": CDC_SETTINGS, "require_ssl": True},
        "cleanup_resources",
        (_target(),),
        {},
    ),
    (
        "recreate_stream",
        "cdc_recreate_stream",
        {
            "source_id": SOURCE_ID,
            "cdc_settings": CDC_SETTINGS,
            "default_schema": "analytics",
            "tables": ["analytics.orders"],
            "require_ssl": True,
        },
        "recreate_stream",
        (_target(default_schema="analytics"),),
        {"tables": ["analytics.orders"]},
    ),
    (
        "alter_tables_add",
        "cdc_alter_tables",
        {
            "source_id": SOURCE_ID,
            "cdc_settings": CDC_SETTINGS,
            "default_schema": "public",
            "require_ssl": True,
            "schema": "public",
            "table": "orders",
            "add": True,
            "active_cdc_tables": ["public.users"],
        },
        "add_table",
        (_target(), "public", "orders"),
        {"active_cdc_tables": ["public.users"]},
    ),
    (
        "alter_tables_remove",
        "cdc_alter_tables",
        {
            "source_id": SOURCE_ID,
            "cdc_settings": CDC_SETTINGS,
            "default_schema": "public",
            "require_ssl": True,
            "schema": "public",
            "table": "orders",
            "add": False,
            "active_cdc_tables": [],
        },
        "remove_table",
        (_target(), "public", "orders"),
        {},
    ),
]


class TestLocalExecutorCDC:
    @parameterized.expand(DELEGATION_CASES)
    def test_delegates_to_the_postgres_adapter_with_a_resolved_target(
        self,
        _name: str,
        method: str,
        kwargs: dict[str, Any],
        adapter_method: str,
        expected_args: tuple[Any, ...],
        expected_kwargs: dict[str, Any],
    ) -> None:
        result = object()
        with patch.object(PostgresCDCAdapter, adapter_method, return_value=result) as mock_adapter:
            returned = getattr(LocalExecutor(), method)(ExternalDataSourceType.SUPABASE, CONFIG, TEAM_ID, **kwargs)

        mock_adapter.assert_called_once_with(*expected_args, **expected_kwargs)
        if method not in ("cdc_cleanup_resources", "cdc_alter_tables"):
            assert returned is result

    @parameterized.expand([(case[0], case[1], case[2], case[3]) for case in DELEGATION_CASES])
    def test_adapter_error_propagates(
        self, _name: str, method: str, kwargs: dict[str, Any], adapter_method: str
    ) -> None:
        error = psycopg.OperationalError("connection refused")
        with patch.object(PostgresCDCAdapter, adapter_method, side_effect=error):
            with pytest.raises(psycopg.OperationalError) as raised:
                getattr(LocalExecutor(), method)(ExternalDataSourceType.POSTGRES, CONFIG, TEAM_ID, **kwargs)

        assert raised.value is error

    @parameterized.expand(
        [("returns_errors", ["wal_level must be logical"], None), ("raises", None, ValueError("bug"))]
    )
    def test_check_prerequisites_before_the_source_exists_runs_the_source_class_check(
        self, _name: str, result: list[str] | None, error: Exception | None
    ) -> None:
        with patch.object(
            PostgresSource, "check_cdc_prerequisites", return_value=result, side_effect=error
        ) as mock_check:
            call = lambda: LocalExecutor().cdc_check_prerequisites(  # noqa: E731
                ExternalDataSourceType.POSTGRES,
                CONFIG,
                TEAM_ID,
                management_mode="posthog",
                tables=["public.orders"],
                setup={"cdc_slot_name": "slot"},
            )
            if error is not None:
                with pytest.raises(ValueError):
                    call()
            else:
                assert call() == result

        mock_check.assert_called_once_with(
            CONFIG,
            management_mode="posthog",
            tables=["public.orders"],
            setup={"cdc_slot_name": "slot"},
            require_ssl=True,
            team_id=TEAM_ID,
        )

    @parameterized.expand([(case[0], case[1], case[2]) for case in DELEGATION_CASES])
    def test_refuses_a_source_type_without_cdc(self, _name: str, method: str, kwargs: dict[str, Any]) -> None:
        with pytest.raises(CDCUnsupportedSourceTypeError):
            getattr(LocalExecutor(), method)(ExternalDataSourceType.STRIPE, CONFIG, TEAM_ID, **kwargs)

    def test_refuses_a_config_that_is_not_postgres(self) -> None:
        with pytest.raises(TypeError):
            LocalExecutor().cdc_get_status(
                ExternalDataSourceType.POSTGRES,
                object(),  # type: ignore[arg-type]
                TEAM_ID,
                source_id=SOURCE_ID,
                cdc_settings=CDC_SETTINGS,
                require_ssl=True,
            )


@contextmanager
def _source_database(conn: MagicMock):
    """Opens a real `cdc_pg_connection` from the target, answered by `conn` instead of a server."""

    @contextmanager
    def fake_tunnel(self, config, team_id=None, source_type=None):
        yield (config.host, config.port)

    with (
        patch.object(PostgresSource, "with_ssh_tunnel", fake_tunnel),
        patch(f"{_POSTGRES}._connect_to_postgres", return_value=conn) as mock_connect,
    ):
        yield mock_connect


def _validate_prerequisites(adapter: PostgresCDCAdapter, target: PostgresCDCTarget) -> Any:
    with patch(
        "products.warehouse_sources.backend.temporal.data_imports.sources.postgres.cdc.prerequisite_validator.validate_cdc_prerequisites",
        return_value=[],
    ) as mock_validate:
        adapter.validate_prerequisites(target, management_mode="posthog", tables=[], schema="public", setup={})
    return mock_validate.call_args.kwargs["publication_name"]


def _recreate_missing_publication(adapter: PostgresCDCAdapter, target: PostgresCDCTarget) -> Any:
    with (
        patch(
            f"{_ADAPTER}.add_table_to_publication",
            side_effect=[psycopg.errors.UndefinedObject("publication does not exist"), None],
        ),
        patch(f"{_ADAPTER}.publication_exists", return_value=False),
        patch(f"{_ADAPTER}.create_publication") as mock_create,
    ):
        adapter.add_table(target, "public", "orders", active_cdc_tables=["public.orders"])
    return mock_create.call_args.args[1]


# (case name, call, expected result). Each runs the adapter call against a target, with only the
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
]


@pytest.mark.django_db
class TestPostgresCDCAdapterWithTarget:
    @parameterized.expand(NO_ORM_CASES)
    def test_runs_without_reading_the_database(self, _name: str, call: Any, expected: Any) -> None:
        conn = MagicMock()
        with (
            _source_database(conn) as mock_connect,
            patch(f"{_ADAPTER}.slot_exists", return_value=False),
            patch(f"{_ADAPTER}.publication_exists", return_value=False),
            patch(f"{_ADAPTER}.get_slot_lag_bytes", return_value=7),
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
                PostgresCDCAdapter().add_table(_target(), "public", "orders", active_cdc_tables=active_cdc_tables)
                mock_create.assert_called_once()
            else:
                with pytest.raises(expected_error):
                    PostgresCDCAdapter().add_table(_target(), "public", "orders", active_cdc_tables=active_cdc_tables)
                mock_create.assert_not_called()

    def test_add_table_needs_the_active_tables_for_a_target(self) -> None:
        with (
            _source_database(MagicMock()),
            patch(f"{_ADAPTER}.add_table_to_publication", side_effect=psycopg.errors.UndefinedObject("missing")),
            patch(f"{_ADAPTER}.publication_exists", return_value=False),
            pytest.raises(TypeError),
        ):
            PostgresCDCAdapter().add_table(_target(), "public", "orders")


@pytest.mark.django_db
class TestDjangoSideCDCCalls:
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
    def test_resolve_reads_connection_cdc_settings_and_default_schema(
        self, _name: str, schema: str | None, expected_schema: str
    ) -> None:
        inputs: dict[str, Any] = {**CONNECTION_INPUTS, **CDC_SETTINGS}
        if schema is None:
            inputs.pop("schema")
        else:
            inputs["schema"] = schema
        source = self._source(inputs)

        target = resolve_cdc_target(source)

        assert target.source_id == str(source.id)
        assert target.team_id == source.team_id
        assert target.config.host == "db.example.com"
        assert target.config.password == "pass"
        assert dict(target.cdc_settings) == CDC_SETTINGS
        assert target.default_schema == expected_schema

    def test_setup_reports_an_unreadable_connection_config_as_a_failed_setup(self) -> None:
        source = self._source({"host": "db.example.com"})

        with patch.object(PostgresCDCAdapter, "setup_resources") as mock_setup:
            fields, error = setup_cdc_resources(source, {"cdc_management_mode": "posthog"})

        assert fields == {}
        assert error is not None and error.startswith("Failed to create replication slot:")
        mock_setup.assert_not_called()

    def test_cleanup_stays_best_effort_when_the_connection_config_is_unreadable(self) -> None:
        source = self._source({"host": "db.example.com", **CDC_SETTINGS})

        with patch.object(PostgresCDCAdapter, "cleanup_resources") as mock_cleanup:
            cleanup_cdc_resources(source)

        mock_cleanup.assert_not_called()
