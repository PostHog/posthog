from typing import Any, cast

import pytest
from unittest.mock import MagicMock, patch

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
from products.warehouse_sources.backend.temporal.data_imports.cdc.source_mixin import CDCSourceMixin
from products.warehouse_sources.backend.temporal.data_imports.cdc.target import CDCTarget
from products.warehouse_sources.backend.temporal.data_imports.sources.common.config import Config
from products.warehouse_sources.backend.types import ExternalDataSourceType

_EXECUTOR = "products.warehouse_sources.backend.connector_gateway.executor"
_GATEWAY_CDC = "products.warehouse_sources.backend.connector_gateway.cdc"

TEAM_ID = 7
CONFIG = cast(Config, object())
TARGET = CDCTarget(
    source_id="019ef4e8-3bfd-0000-63c8-31abf0d57db8",
    source_type=ExternalDataSourceType.SUPABASE,
    team_id=TEAM_ID,
    config=CONFIG,
    require_ssl=False,
    cdc_settings={"cdc_enabled": True, "cdc_slot_name": "posthog_slot"},
    default_schema="analytics",
)


class FakeAdapterError(Exception):
    pass


# (case name, executor method, args, adapter method, expected adapter args, expected adapter kwargs)
DELEGATION_CASES: list[tuple[str, str, Any, str, tuple[Any, ...], dict[str, Any]]] = [
    (
        "check_prerequisites_for_existing_source",
        "cdc_check_prerequisites",
        CdcCheckPrerequisitesArgs(
            management_mode="self_managed",
            tables=["public.orders"],
            setup={"cdc_publication_name": "customer_pub"},
            default_schema="analytics",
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
        CdcAlterTablesArgs(table_schema="public", table="orders", add=True, active_cdc_tables=["public.users"]),
        "add_table",
        (TARGET, "public", "orders", ["public.users"]),
        {},
    ),
    (
        "alter_tables_remove",
        "cdc_alter_tables",
        CdcAlterTablesArgs(table_schema="public", table="orders", add=False, active_cdc_tables=[]),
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
        adapter = MagicMock()
        with patch(f"{_EXECUTOR}.get_cdc_adapter_for_type", return_value=adapter) as get_adapter:
            returned = _call(method, ExternalDataSourceType.SUPABASE, args)

        get_adapter.assert_called_once_with(ExternalDataSourceType.SUPABASE)
        getattr(adapter, adapter_method).assert_called_once_with(*expected_args, **expected_kwargs)
        if method not in ("cdc_cleanup_resources", "cdc_alter_tables"):
            assert returned is getattr(adapter, adapter_method).return_value

    @parameterized.expand([(case[0], case[1], case[2], case[3]) for case in DELEGATION_CASES])
    def test_adapter_error_propagates(self, _name: str, method: str, args: Any, adapter_method: str) -> None:
        error = FakeAdapterError("connection refused")
        adapter = MagicMock()
        getattr(adapter, adapter_method).side_effect = error
        with patch(f"{_EXECUTOR}.get_cdc_adapter_for_type", return_value=adapter):
            with pytest.raises(FakeAdapterError) as raised:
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
        source = MagicMock(spec=CDCSourceMixin)
        source.check_cdc_prerequisites.return_value = result
        source.check_cdc_prerequisites.side_effect = error
        with (
            patch(f"{_EXECUTOR}.SourceRegistry.get_source", return_value=source),
            patch(f"{_EXECUTOR}.get_cdc_adapter_for_type") as get_adapter,
        ):
            if error is not None:
                with pytest.raises(ValueError):
                    LocalExecutor().cdc_check_prerequisites(ExternalDataSourceType.POSTGRES, target, args)
            else:
                assert LocalExecutor().cdc_check_prerequisites(ExternalDataSourceType.POSTGRES, target, args) == result

        source.check_cdc_prerequisites.assert_called_once_with(
            CONFIG,
            management_mode="posthog",
            tables=["public.orders"],
            setup={"cdc_slot_name": "slot"},
            require_ssl=True,
            team_id=TEAM_ID,
        )
        get_adapter.assert_not_called()


@pytest.mark.django_db
class TestDjangoSideCDCCalls:
    def _source(self) -> ExternalDataSource:
        team = Team.objects.create(organization=Organization.objects.create(name="org"))
        return ExternalDataSource.objects.create(team=team, source_type=ExternalDataSourceType.POSTGRES, job_inputs={})

    def test_setup_reports_an_unreadable_source_as_a_failed_setup(self) -> None:
        adapter = MagicMock()
        adapter.resolve_target.side_effect = FakeAdapterError("missing field 'host'")
        adapter.setup_error_message.return_value = "Failed to create replication slot: missing field 'host'"
        with (
            patch(f"{_GATEWAY_CDC}.get_cdc_adapter_for_type", return_value=adapter),
            patch(f"{_GATEWAY_CDC}.get_executor") as get_executor,
        ):
            fields, error = setup_cdc_resources(self._source(), {"cdc_management_mode": "posthog"})

        assert (fields, error) == ({}, "Failed to create replication slot: missing field 'host'")
        get_executor.assert_not_called()

    @parameterized.expand(
        [
            ("cleanup", lambda source: cleanup_cdc_resources(source)),
            ("remove_table", lambda source: remove_cdc_table(source, "public", "orders")),
        ]
    )
    def test_best_effort_calls_survive_an_unreadable_source(self, _name: str, call: Any) -> None:
        adapter = MagicMock()
        adapter.resolve_target.side_effect = FakeAdapterError("missing field 'host'")
        with (
            patch(f"{_GATEWAY_CDC}.get_cdc_adapter_for_type", return_value=adapter),
            patch(f"{_GATEWAY_CDC}.get_executor") as get_executor,
        ):
            call(self._source())

        get_executor.assert_not_called()

    @parameterized.expand(
        [
            ("reads_stored_tables", None, ["public.users"]),
            ("uses_caller_tables", ["public.orders"], ["public.orders"]),
        ]
    )
    def test_add_table_sends_the_active_cdc_tables(
        self, _name: str, passed_tables: list[str] | None, expected_tables: list[str]
    ) -> None:
        source = self._source()
        for name, fields in [
            ("users", {"should_sync": True, "sync_type": "cdc"}),
            ("paused", {"should_sync": False, "sync_type": "cdc"}),
            ("events", {"should_sync": True, "sync_type": "incremental"}),
        ]:
            ExternalDataSchema.objects.create(team=source.team, source=source, name=name, **fields)
        adapter = MagicMock()
        adapter.resolve_target.return_value = CDCTarget(
            source_id=str(source.id),
            source_type=ExternalDataSourceType.POSTGRES,
            team_id=source.team_id,
            config=CONFIG,
            require_ssl=True,
        )
        with (
            patch(f"{_GATEWAY_CDC}.get_cdc_adapter_for_type", return_value=adapter),
            patch(f"{_GATEWAY_CDC}.get_executor") as get_executor,
        ):
            add_cdc_table(source, "public", "orders", passed_tables)

        get_executor.return_value.cdc_alter_tables.assert_called_once_with(
            ExternalDataSourceType.POSTGRES,
            adapter.resolve_target.return_value,
            CdcAlterTablesArgs(table_schema="public", table="orders", add=True, active_cdc_tables=expected_tables),
        )
