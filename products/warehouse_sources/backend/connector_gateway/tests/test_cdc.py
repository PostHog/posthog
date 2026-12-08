from typing import Any

import pytest
from unittest.mock import patch

import psycopg
from parameterized import parameterized

from posthog.models import Organization, Team

from products.warehouse_sources.backend.connector_gateway.cdc import (
    add_cdc_table,
    cleanup_cdc_resources,
    remove_cdc_table,
    setup_cdc_resources,
)
from products.warehouse_sources.backend.connector_gateway.cdc_args import (
    CdcAlterTablesArgs,
    CdcCheckPrerequisitesArgs,
    CdcRecreateStreamArgs,
    CdcSetupResourcesArgs,
)
from products.warehouse_sources.backend.connector_gateway.executor import LocalExecutor
from products.warehouse_sources.backend.models.external_data_schema import ExternalDataSchema
from products.warehouse_sources.backend.models.external_data_source import ExternalDataSource
from products.warehouse_sources.backend.temporal.data_imports.cdc.adapters import CDCUnsupportedSourceTypeError
from products.warehouse_sources.backend.temporal.data_imports.cdc.target import CDCTarget
from products.warehouse_sources.backend.temporal.data_imports.sources.postgres.cdc.adapter import PostgresCDCAdapter
from products.warehouse_sources.backend.temporal.data_imports.sources.postgres.source import PostgresSource
from products.warehouse_sources.backend.types import ExternalDataSourceType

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
TARGET = CDCTarget(
    source_id=SOURCE_ID,
    source_type=ExternalDataSourceType.SUPABASE,
    team_id=TEAM_ID,
    config=CONFIG,
    require_ssl=False,
    cdc_settings=CDC_SETTINGS,
    default_schema="analytics",
)

# (case name, executor method, args, adapter method, expected adapter args, expected adapter kwargs)
DELEGATION_CASES: list[tuple[str, str, Any, str, tuple[Any, ...], dict[str, Any]]] = [
    (
        "check_prerequisites_for_existing_source",
        "cdc_check_prerequisites",
        CdcCheckPrerequisitesArgs(
            management_mode="self_managed",
            tables=["public.orders"],
            setup={"cdc_publication_name": "customer_pub"},
            schema="analytics",
        ),
        "validate_prerequisites",
        (TARGET,),
        {
            "management_mode": "self_managed",
            "tables": ["public.orders"],
            "schema": "analytics",
            "setup": {"cdc_publication_name": "customer_pub"},
        },
    ),
    ("get_status", "cdc_get_status", None, "get_status", (TARGET,), {}),
    (
        "setup_resources",
        "cdc_setup_resources",
        CdcSetupResourcesArgs(setup={"cdc_management_mode": "posthog"}),
        "setup_resources",
        (TARGET, {"cdc_management_mode": "posthog"}),
        {},
    ),
    ("cleanup_resources", "cdc_cleanup_resources", None, "cleanup_resources", (TARGET,), {}),
    (
        "recreate_stream",
        "cdc_recreate_stream",
        CdcRecreateStreamArgs(tables=["analytics.orders"]),
        "recreate_stream",
        (TARGET,),
        {"tables": ["analytics.orders"]},
    ),
    (
        "alter_tables_add",
        "cdc_alter_tables",
        CdcAlterTablesArgs(schema="public", table="orders", add=True, active_cdc_tables=["public.users"]),
        "add_table",
        (TARGET, "public", "orders", ["public.users"]),
        {},
    ),
    (
        "alter_tables_remove",
        "cdc_alter_tables",
        CdcAlterTablesArgs(schema="public", table="orders", add=False, active_cdc_tables=[]),
        "remove_table",
        (TARGET, "public", "orders"),
        {},
    ),
]


def _call(method: str, source_type: str, args: Any) -> Any:
    call_args = (source_type, TARGET) if args is None else (source_type, TARGET, args)
    return getattr(LocalExecutor(), method)(*call_args)


class TestLocalExecutorCDC:
    @parameterized.expand(DELEGATION_CASES)
    def test_delegates_to_the_engine_adapter(
        self,
        _name: str,
        method: str,
        args: Any,
        adapter_method: str,
        expected_args: tuple[Any, ...],
        expected_kwargs: dict[str, Any],
    ) -> None:
        result = object()
        with patch.object(PostgresCDCAdapter, adapter_method, return_value=result) as mock_adapter:
            returned = _call(method, ExternalDataSourceType.SUPABASE, args)

        mock_adapter.assert_called_once_with(*expected_args, **expected_kwargs)
        if method not in ("cdc_cleanup_resources", "cdc_alter_tables"):
            assert returned is result

    @parameterized.expand([(case[0], case[1], case[2], case[3]) for case in DELEGATION_CASES])
    def test_adapter_error_propagates(self, _name: str, method: str, args: Any, adapter_method: str) -> None:
        error = psycopg.OperationalError("connection refused")
        with patch.object(PostgresCDCAdapter, adapter_method, side_effect=error):
            with pytest.raises(psycopg.OperationalError) as raised:
                _call(method, ExternalDataSourceType.POSTGRES, args)

        assert raised.value is error

    @parameterized.expand([(case[0], case[1], case[2]) for case in DELEGATION_CASES])
    def test_refuses_a_source_type_without_cdc(self, _name: str, method: str, args: Any) -> None:
        with pytest.raises(CDCUnsupportedSourceTypeError):
            _call(method, ExternalDataSourceType.STRIPE, args)

    @parameterized.expand(
        [("returns_errors", ["wal_level must be logical"], None), ("raises", None, ValueError("bug"))]
    )
    def test_check_prerequisites_before_the_source_exists_runs_the_source_class_check(
        self, _name: str, result: list[str] | None, error: Exception | None
    ) -> None:
        target = CDCTarget(
            source_id=None,
            source_type=ExternalDataSourceType.POSTGRES,
            team_id=TEAM_ID,
            config=CONFIG,
            require_ssl=True,
        )
        args = CdcCheckPrerequisitesArgs(
            management_mode="posthog", tables=["public.orders"], setup={"cdc_slot_name": "slot"}
        )
        with (
            patch.object(PostgresSource, "check_cdc_prerequisites", return_value=result, side_effect=error) as check,
            patch.object(PostgresCDCAdapter, "validate_prerequisites") as validate,
        ):
            if error is not None:
                with pytest.raises(ValueError):
                    LocalExecutor().cdc_check_prerequisites(ExternalDataSourceType.POSTGRES, target, args)
            else:
                assert LocalExecutor().cdc_check_prerequisites(ExternalDataSourceType.POSTGRES, target, args) == result

        check.assert_called_once_with(
            CONFIG,
            management_mode="posthog",
            tables=["public.orders"],
            setup={"cdc_slot_name": "slot"},
            require_ssl=True,
            team_id=TEAM_ID,
        )
        validate.assert_not_called()


@pytest.mark.django_db
class TestDjangoSideCDCCalls:
    def _source(self, job_inputs: dict[str, Any]) -> ExternalDataSource:
        team = Team.objects.create(organization=Organization.objects.create(name="org"))
        return ExternalDataSource.objects.create(
            team=team, source_type=ExternalDataSourceType.POSTGRES, job_inputs=job_inputs
        )

    def test_setup_reports_an_unreadable_connection_config_as_a_failed_setup(self) -> None:
        source = self._source({"host": "db.example.com"})

        with patch.object(PostgresCDCAdapter, "setup_resources") as mock_setup:
            fields, error = setup_cdc_resources(source, {"cdc_management_mode": "posthog"})

        assert fields == {}
        assert error is not None and error.startswith("Failed to create replication slot:")
        mock_setup.assert_not_called()

    @parameterized.expand(
        [
            ("cleanup", lambda source: cleanup_cdc_resources(source), "cleanup_resources"),
            ("remove_table", lambda source: remove_cdc_table(source, "public", "orders"), "remove_table"),
        ]
    )
    def test_best_effort_calls_survive_an_unreadable_connection_config(
        self, _name: str, call: Any, adapter_method: str
    ) -> None:
        source = self._source({"host": "db.example.com", **CDC_SETTINGS})

        with patch.object(PostgresCDCAdapter, adapter_method) as mock_adapter:
            call(source)

        mock_adapter.assert_not_called()

    def test_add_table_passes_the_active_cdc_tables_of_the_source(self) -> None:
        source = self._source({**CONNECTION_INPUTS, **CDC_SETTINGS})
        for name, fields in [
            ("users", {"should_sync": True, "sync_type": "cdc"}),
            ("paused", {"should_sync": False, "sync_type": "cdc"}),
            ("events", {"should_sync": True, "sync_type": "incremental"}),
        ]:
            ExternalDataSchema.objects.create(team=source.team, source=source, name=name, **fields)

        with patch.object(PostgresCDCAdapter, "add_table") as mock_add:
            add_cdc_table(source, "public", "orders")

        target, schema, table, active_cdc_tables = mock_add.call_args.args
        assert target.source_id == str(source.id)
        assert (schema, table) == ("public", "orders")
        assert active_cdc_tables == ["public.users"]
