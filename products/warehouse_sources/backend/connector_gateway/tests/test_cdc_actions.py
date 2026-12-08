from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import pytest
from unittest.mock import patch

from django.core.exceptions import ImproperlyConfigured

from psycopg import OperationalError
from sshtunnel import BaseSSHTunnelForwarderError

from products.warehouse_sources.backend.connector_gateway.cdc_actions import run_cdc_action
from products.warehouse_sources.backend.connector_gateway.contract import (
    ACTIONS,
    ActionArgs,
    CdcAlterTablesArgs,
    CdcCheckPrerequisitesArgs,
    CdcPrerequisitesResult,
    CdcRecreateStreamArgs,
    CdcSetupResourcesArgs,
    CdcSourceArgs,
    CdcSourceFieldsResult,
    CdcStatusResult,
    ConnectorAction,
    NoResult,
    ResolvedConfig,
    SourceErrorCode,
    TeamContext,
    TokenRefreshRequired,
    build_request,
)
from products.warehouse_sources.backend.connector_gateway.source_actions import SourceActionOutcome
from products.warehouse_sources.backend.temporal.data_imports.cdc.target import CDCTarget
from products.warehouse_sources.backend.temporal.data_imports.sources.common.mixins import (
    HostNotAllowedError,
    TemporaryHostResolutionError,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.postgres.cdc.adapter import PostgresCDCAdapter
from products.warehouse_sources.backend.temporal.data_imports.sources.postgres.postgres import SSLRequiredError
from products.warehouse_sources.backend.temporal.data_imports.sources.postgres.source import PostgresSource

POSTGRES_INPUTS = {
    "host": "db.example.com",
    "port": "5432",
    "database": "app",
    "user": "reader",
    "password": "pw",
    "schema": "sales",
}
SETTINGS = {"cdc_slot_name": "slot", "cdc_publication_name": "pub", "cdc_management_mode": "posthog"}
SOURCE = {"source_id": "s1", "cdc_settings": SETTINGS, "require_ssl": True}
CDC_ACTIONS = [action for action in ConnectorAction if str(action).startswith("cdc.")]


def _call(
    action: ConnectorAction,
    args: ActionArgs,
    *,
    source_type: str = "Postgres",
    job_inputs: dict[str, Any] | None = None,
) -> SourceActionOutcome:
    request = build_request(
        action=action,
        args=args,
        request_id="req-1",
        team=TeamContext(team_id=7, organization_id="org-1", region="us"),
        config=ResolvedConfig(source_type=source_type, job_inputs=job_inputs or POSTGRES_INPUTS),
    )
    return run_cdc_action(request)


@contextmanager
def _adapter(method: str, result: Any = None, *, error: Exception | None = None) -> Iterator[list[tuple[Any, ...]]]:
    calls: list[tuple[Any, ...]] = []

    def record(self: Any, *args: Any, **kwargs: Any) -> Any:
        calls.append((*args, kwargs))
        if error is not None:
            raise error
        return result

    with patch.object(PostgresCDCAdapter, method, record):
        yield calls


def _assert_target(target: CDCTarget, **expected: Any) -> None:
    assert (target.team_id, target.source_type, getattr(target.config, "host", None)) == (
        7,
        "Postgres",
        "db.example.com",
    )
    assert {name: getattr(target, name) for name in expected} == expected


def test_checking_a_new_source_runs_the_check_of_the_source_class() -> None:
    seen: dict[str, Any] = {}

    def check(self: Any, config: Any, **kwargs: Any) -> list[str]:
        seen.update(kwargs, host=config.host)
        return ["wal_level is not logical"]

    args = CdcCheckPrerequisitesArgs(management_mode="posthog", tables=["orders"], setup={"k": "v"}, require_ssl=False)
    with patch.object(PostgresSource, "check_cdc_prerequisites", check):
        outcome = _call(ConnectorAction.CDC_CHECK_PREREQUISITES, args)

    assert outcome.result == CdcPrerequisitesResult(errors=["wal_level is not logical"])
    assert seen == {
        "host": "db.example.com",
        "management_mode": "posthog",
        "tables": ["orders"],
        "setup": {"k": "v"},
        "require_ssl": False,
        "team_id": 7,
    }


def test_checking_an_existing_source_runs_the_adapter_on_a_target() -> None:
    args = CdcCheckPrerequisitesArgs(
        management_mode="self_managed", tables=["orders"], setup={}, source_id="s1", default_schema="sales"
    )
    with _adapter("validate_prerequisites", ["no slot"]) as calls:
        outcome = _call(ConnectorAction.CDC_CHECK_PREREQUISITES, args)

    assert outcome.result == CdcPrerequisitesResult(errors=["no slot"])
    target, extra = calls[0]
    _assert_target(target, source_id="s1", require_ssl=True, default_schema="sales")
    assert extra == {"management_mode": "self_managed", "tables": ["orders"], "schema": "sales", "setup": {}}


STATUS = {
    "slot_name": "slot",
    "publication_name": "pub",
    "slot_exists": True,
    "publication_exists": False,
    "lag_bytes": 12,
    "published_tables": ["sales.orders"],
}


@pytest.mark.parametrize(
    ("action", "args", "method", "adapter_result", "expected", "target_values"),
    [
        pytest.param(
            ConnectorAction.CDC_GET_STATUS,
            CdcSourceArgs(**SOURCE),
            "get_status",
            STATUS,
            CdcStatusResult(**STATUS),
            {"source_id": "s1", "require_ssl": True, "cdc_settings": SETTINGS},
            id="status",
        ),
        pytest.param(
            ConnectorAction.CDC_SETUP_RESOURCES,
            CdcSetupResourcesArgs(source_id="s1", setup={"cdc_slot_name": "mine"}, require_ssl=False),
            "setup_resources",
            ({"cdc_slot_name": "mine", "cdc_consistent_point": "0/1"}, None),
            CdcSourceFieldsResult(source_fields={"cdc_slot_name": "mine", "cdc_consistent_point": "0/1"}),
            {"source_id": "s1", "require_ssl": False},
            id="setup",
        ),
        pytest.param(
            ConnectorAction.CDC_SETUP_RESOURCES,
            CdcSetupResourcesArgs(source_id="s1", setup={}, require_ssl=True),
            "setup_resources",
            ({}, "A replication slot named 'slot' already exists on your database."),
            CdcSourceFieldsResult(
                source_fields={}, error="A replication slot named 'slot' already exists on your database."
            ),
            {"source_id": "s1"},
            id="setup_failure_is_a_result",
        ),
        pytest.param(
            ConnectorAction.CDC_CLEANUP_RESOURCES,
            CdcSourceArgs(**SOURCE),
            "cleanup_resources",
            None,
            NoResult(),
            {"source_id": "s1", "cdc_settings": SETTINGS},
            id="cleanup",
        ),
        pytest.param(
            ConnectorAction.CDC_RECREATE_STREAM,
            CdcRecreateStreamArgs(**SOURCE, default_schema="sales", tables=["sales.orders"]),
            "recreate_stream",
            {"cdc_consistent_point": "0/2"},
            CdcSourceFieldsResult(source_fields={"cdc_consistent_point": "0/2"}),
            {"source_id": "s1", "default_schema": "sales", "cdc_settings": SETTINGS},
            id="recreate",
        ),
    ],
)
def test_a_cdc_action_runs_the_adapter_on_a_target_built_from_the_request(
    action: ConnectorAction,
    args: ActionArgs,
    method: str,
    adapter_result: Any,
    expected: Any,
    target_values: dict[str, Any],
) -> None:
    with _adapter(method, adapter_result) as calls:
        outcome = _call(action, args)

    assert outcome.error is None
    assert outcome.result == expected
    assert type(outcome.result) is ACTIONS[action].result_model
    _assert_target(calls[0][0], **target_values)


@pytest.mark.parametrize(("add", "method"), [(True, "add_table"), (False, "remove_table")])
def test_altering_the_tables_adds_or_removes_one_table(add: bool, method: str) -> None:
    args = CdcAlterTablesArgs(
        **SOURCE,
        default_schema="sales",
        table_schema="app",
        table="orders",
        add=add,
        active_cdc_tables=["sales.customers"],
    )
    with _adapter(method) as calls:
        outcome = _call(ConnectorAction.CDC_ALTER_TABLES, args)

    assert outcome.result == NoResult()
    call = calls[0]
    _assert_target(call[0], source_id="s1", default_schema="sales")
    assert call[1:3] == ("app", "orders")
    assert call[3:] == ((["sales.customers"], {}) if add else ({},))


def test_every_cdc_action_is_covered_by_the_cases() -> None:
    assert len(CDC_ACTIONS) == 6


_ALTER = CdcAlterTablesArgs(
    **SOURCE, default_schema="sales", table_schema="sales", table="orders", add=True, active_cdc_tables=[]
)
_ARGS: dict[ConnectorAction, tuple[ActionArgs, str]] = {
    ConnectorAction.CDC_GET_STATUS: (CdcSourceArgs(**SOURCE), "get_status"),
    ConnectorAction.CDC_SETUP_RESOURCES: (
        CdcSetupResourcesArgs(source_id="s1", setup={}, require_ssl=True),
        "setup_resources",
    ),
    ConnectorAction.CDC_CLEANUP_RESOURCES: (CdcSourceArgs(**SOURCE), "cleanup_resources"),
    ConnectorAction.CDC_RECREATE_STREAM: (
        CdcRecreateStreamArgs(**SOURCE, default_schema="sales", tables=[]),
        "recreate_stream",
    ),
    ConnectorAction.CDC_ALTER_TABLES: (_ALTER, "add_table"),
    ConnectorAction.CDC_CHECK_PREREQUISITES: (
        CdcCheckPrerequisitesArgs(management_mode="posthog", tables=[], setup={}, source_id="s1"),
        "validate_prerequisites",
    ),
}


@pytest.mark.parametrize("action", list(_ARGS))
@pytest.mark.parametrize(
    ("error", "code", "expected"),
    [
        pytest.param(OperationalError("connection refused"), SourceErrorCode.CONNECTION_FAILED, True, id="operational"),
        pytest.param(
            BaseSSHTunnelForwarderError("tunnel closed"), SourceErrorCode.SSH_TUNNEL_FAILED, True, id="ssh_tunnel"
        ),
        pytest.param(SSLRequiredError("SSL is required"), SourceErrorCode.SSL_REQUIRED, True, id="ssl_required"),
        pytest.param(
            HostNotAllowedError("Database host not allowed"), SourceErrorCode.HOST_NOT_ALLOWED, True, id="host"
        ),
        pytest.param(
            TemporaryHostResolutionError("Temporary failure resolving"),
            SourceErrorCode.TEMPORARY_HOST_RESOLUTION,
            True,
            id="temporary_resolution",
        ),
        pytest.param(RuntimeError("no slot name"), SourceErrorCode.UNEXPECTED, False, id="any"),
    ],
)
def test_a_cdc_failure_keeps_the_text_that_the_views_put_after_their_sentence(
    action: ConnectorAction, error: Exception, code: SourceErrorCode, expected: bool
) -> None:
    args, method = _ARGS[action]
    with _adapter(method, error=error):
        outcome = _call(action, args)

    assert outcome.result is None and outcome.error is not None
    assert (outcome.error.code, outcome.error.expected) == (code, expected)
    assert outcome.error.user_message == str(error)
    assert outcome.error.exception_type == f"{type(error).__module__}.{type(error).__qualname__}"


@pytest.mark.parametrize("action", list(_ARGS))
def test_a_token_refresh_or_a_missing_store_reaches_the_dispatcher_unclassified(action: ConnectorAction) -> None:
    args, method = _ARGS[action]
    with _adapter(method, error=TokenRefreshRequired(5)), pytest.raises(TokenRefreshRequired):
        _call(action, args)
    with _adapter(method, error=ImproperlyConfigured("no database")), pytest.raises(ImproperlyConfigured):
        _call(action, args)


@pytest.mark.parametrize(
    ("fixable", "connection", "code", "message", "expected"),
    [
        pytest.param(
            "Make the user the owner of the table.",
            False,
            SourceErrorCode.PERMISSION_DENIED,
            "Make the user the owner of the table.",
            True,
            id="customer_can_fix",
        ),
        pytest.param(
            None, True, SourceErrorCode.CONNECTION_FAILED, "server closed the connection", True, id="connection"
        ),
        pytest.param(None, False, SourceErrorCode.UNEXPECTED, "server closed the connection", False, id="other"),
    ],
)
def test_adding_a_table_that_cannot_join_says_what_the_customer_can_do(
    fixable: str | None, connection: bool, code: SourceErrorCode, message: str, expected: bool
) -> None:
    error = RuntimeError("server closed the connection")
    with (
        patch.object(PostgresCDCAdapter, "customer_fixable_error_message", lambda self, exc: fixable),
        patch.object(PostgresCDCAdapter, "is_connection_error", lambda self, exc: connection),
        _adapter("add_table", error=error),
    ):
        outcome = _call(ConnectorAction.CDC_ALTER_TABLES, _ALTER)

    assert outcome.error is not None
    assert (outcome.error.code, outcome.error.user_message, outcome.error.expected) == (code, message, expected)


def test_removing_a_table_uses_the_failure_rules_of_the_other_calls() -> None:
    args = CdcAlterTablesArgs(**{**_ALTER.model_dump(), "add": False})
    with (
        patch.object(PostgresCDCAdapter, "customer_fixable_error_message", lambda self, exc: "A fix."),
        _adapter("remove_table", error=RuntimeError("boom")),
    ):
        outcome = _call(ConnectorAction.CDC_ALTER_TABLES, args)

    assert outcome.error is not None
    assert (outcome.error.code, outcome.error.user_message) == (SourceErrorCode.UNEXPECTED, "boom")


@pytest.mark.parametrize("action", list(_ARGS))
def test_a_source_type_without_cdc_is_refused_with_its_message(action: ConnectorAction) -> None:
    args, _ = _ARGS[action]
    outcome = _call(action, args, source_type="Stripe", job_inputs={"stripe_secret_key": "sk_test_x"})

    assert outcome.error is not None
    assert outcome.error.code == SourceErrorCode.CDC_UNSUPPORTED_SOURCE_TYPE
    assert outcome.error.user_message == "CDC is not supported for source type: Stripe"
    assert not outcome.error.retryable


def test_a_config_that_does_not_parse_is_invalid_input() -> None:
    outcome = _call(ConnectorAction.CDC_GET_STATUS, CdcSourceArgs(**SOURCE), job_inputs={"host": 1})

    assert outcome.error is not None
    assert outcome.error.code == SourceErrorCode.INVALID_INPUT
