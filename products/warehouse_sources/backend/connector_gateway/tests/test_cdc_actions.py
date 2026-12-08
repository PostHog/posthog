from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any

import pytest
from unittest.mock import patch

from django.core.exceptions import ImproperlyConfigured

from sshtunnel import BaseSSHTunnelForwarderError

from products.warehouse_sources.backend.connector_gateway import cdc_actions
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
from products.warehouse_sources.backend.temporal.data_imports.cdc.adapters import CDCUnsupportedSourceTypeError
from products.warehouse_sources.backend.temporal.data_imports.cdc.errors import CDCErrorCategory, CDCErrorInfo
from products.warehouse_sources.backend.temporal.data_imports.cdc.source_mixin import CDCSourceMixin
from products.warehouse_sources.backend.temporal.data_imports.cdc.target import CDCTarget
from products.warehouse_sources.backend.temporal.data_imports.sources.common.mixins import (
    HostNotAllowedError,
    TemporaryHostResolutionError,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.common.registry import SourceRegistry

SOURCE_TYPE = "GatewayCdcFake"
JOB_INPUTS = {"host": "db.example.com", "schema": "sales"}
SETTINGS = {"cdc_slot_name": "slot", "cdc_publication_name": "pub", "cdc_management_mode": "posthog"}
SOURCE = {"source_id": "s1", "cdc_settings": SETTINGS, "require_ssl": True}
CDC_ACTIONS = [action for action in ConnectorAction if str(action).startswith("cdc.")]


class EngineConnectionError(Exception):
    """A failure of the fake engine's driver that the adapter counts as a failure to reach the database."""


class EngineSslError(Exception):
    pass


class FakeCdcSource(CDCSourceMixin):  # type: ignore[type-arg]
    """A source with CDC. `check_cdc_prerequisites` records what it got."""

    source_type = SOURCE_TYPE  # type: ignore[assignment]
    calls: list[tuple[Any, ...]]

    def __init__(self) -> None:
        self.calls = []

    def parse_config(self, job_inputs: dict[str, Any]) -> Any:
        if not isinstance(job_inputs.get("host"), str):
            raise ValueError("host must be a string")
        return SimpleNamespace(**job_inputs)

    def get_non_retryable_errors(self) -> dict[str, str | None]:
        return {}

    @property
    def get_source_config(self) -> Any:  # type: ignore[override]
        return None

    def check_cdc_prerequisites(  # type: ignore[override]
        self,
        config: Any,
        management_mode: str,
        tables: list[str],
        setup: Any,
        require_ssl: bool = True,
        team_id: int | None = None,
    ) -> list[str]:
        self.calls.append((config.host, management_mode, tables, dict(setup), require_ssl, team_id))
        return ["wal_level is not logical"]


class FakeCdcAdapter:
    """Records the target of each operation, and raises `error` when it is set."""

    def __init__(self) -> None:
        self.calls: list[tuple[Any, ...]] = []
        self.results: dict[str, Any] = {}
        self.error: Exception | None = None
        self.fixable: str | None = None

    def _run(self, name: str, *args: Any, **kwargs: Any) -> Any:
        self.calls.append((name, *args, kwargs))
        if self.error is not None:
            raise self.error
        return self.results.get(name)

    def validate_prerequisites(self, target: CDCTarget, **kwargs: Any) -> Any:
        return self._run("validate_prerequisites", target, **kwargs)

    def get_status(self, target: CDCTarget) -> Any:
        return self._run("get_status", target)

    def setup_resources(self, target: CDCTarget, payload: dict[str, Any]) -> Any:
        return self._run("setup_resources", target, payload)

    def cleanup_resources(self, target: CDCTarget) -> Any:
        return self._run("cleanup_resources", target)

    def recreate_stream(self, target: CDCTarget, tables: list[str]) -> Any:
        return self._run("recreate_stream", target, tables)

    def add_table(self, target: CDCTarget, schema: str, table: str, active_cdc_tables: list[str]) -> Any:
        return self._run("add_table", target, schema, table, active_cdc_tables)

    def remove_table(self, target: CDCTarget, schema: str, table: str) -> Any:
        return self._run("remove_table", target, schema, table)

    def is_connection_error(self, exc: BaseException) -> bool:
        return isinstance(exc, EngineConnectionError | EngineSslError)

    def classify_error(self, exc: BaseException) -> CDCErrorInfo | None:
        if isinstance(exc, EngineSslError):
            return CDCErrorInfo(category=CDCErrorCategory.SSL_REQUIRED, friendly_message="ssl", retryable=False)
        return None

    def customer_fixable_error_message(self, exc: BaseException) -> str | None:
        return self.fixable


@pytest.fixture
def adapter() -> Iterator[FakeCdcAdapter]:
    fake = FakeCdcAdapter()
    with (
        patch.dict(SourceRegistry._sources, {SOURCE_TYPE: FakeCdcSource()}),
        patch.object(cdc_actions, "get_cdc_adapter_for_type", lambda source_type: fake),
    ):
        yield fake


def _call(
    action: ConnectorAction, args: ActionArgs, *, job_inputs: dict[str, Any] | None = None
) -> SourceActionOutcome:
    request = build_request(
        action=action,
        args=args,
        request_id="req-1",
        team=TeamContext(team_id=7, organization_id="org-1", region="us"),
        config=ResolvedConfig(source_type=SOURCE_TYPE, job_inputs=JOB_INPUTS if job_inputs is None else job_inputs),
    )
    return run_cdc_action(request)


def _assert_target(target: CDCTarget, **expected: Any) -> None:
    assert (target.team_id, target.source_type, getattr(target.config, "host", None)) == (
        7,
        SOURCE_TYPE,
        "db.example.com",
    )
    assert {name: getattr(target, name) for name in expected} == expected


def test_checking_a_new_source_runs_the_check_of_the_source_class(adapter: FakeCdcAdapter) -> None:
    args = CdcCheckPrerequisitesArgs(management_mode="posthog", tables=["orders"], setup={"k": "v"}, require_ssl=False)

    outcome = _call(ConnectorAction.CDC_CHECK_PREREQUISITES, args)

    assert outcome.result == CdcPrerequisitesResult(errors=["wal_level is not logical"])
    source = SourceRegistry._sources[SOURCE_TYPE]
    assert isinstance(source, FakeCdcSource)
    assert source.calls == [("db.example.com", "posthog", ["orders"], {"k": "v"}, False, 7)]
    assert adapter.calls == []


def test_checking_an_existing_source_runs_the_adapter_on_a_target(adapter: FakeCdcAdapter) -> None:
    adapter.results["validate_prerequisites"] = ["no slot"]
    args = CdcCheckPrerequisitesArgs(
        management_mode="self_managed", tables=["orders"], setup={}, source_id="s1", default_schema="sales"
    )

    outcome = _call(ConnectorAction.CDC_CHECK_PREREQUISITES, args)

    assert outcome.result == CdcPrerequisitesResult(errors=["no slot"])
    name, target, extra = adapter.calls[0]
    assert name == "validate_prerequisites"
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
    adapter: FakeCdcAdapter,
    action: ConnectorAction,
    args: ActionArgs,
    method: str,
    adapter_result: Any,
    expected: Any,
    target_values: dict[str, Any],
) -> None:
    adapter.results[method] = adapter_result

    outcome = _call(action, args)

    assert outcome.error is None
    assert outcome.result == expected
    assert type(outcome.result) is ACTIONS[action].result_model
    assert adapter.calls[0][0] == method
    _assert_target(adapter.calls[0][1], **target_values)


@pytest.mark.parametrize(("add", "method"), [(True, "add_table"), (False, "remove_table")])
def test_altering_the_tables_adds_or_removes_one_table(adapter: FakeCdcAdapter, add: bool, method: str) -> None:
    args = CdcAlterTablesArgs(
        **SOURCE,
        default_schema="sales",
        table_schema="app",
        table="orders",
        add=add,
        active_cdc_tables=["sales.customers"],
    )

    outcome = _call(ConnectorAction.CDC_ALTER_TABLES, args)

    assert outcome.result == NoResult()
    name, target, *rest = adapter.calls[0]
    assert name == method
    _assert_target(target, source_id="s1", default_schema="sales")
    assert rest[:2] == ["app", "orders"]
    assert rest[2:-1] == ([["sales.customers"]] if add else [])


def test_every_cdc_action_is_covered_by_the_cases() -> None:
    assert len(CDC_ACTIONS) == 6


_ALTER = CdcAlterTablesArgs(
    **SOURCE, default_schema="sales", table_schema="sales", table="orders", add=True, active_cdc_tables=[]
)
_ARGS: dict[ConnectorAction, ActionArgs] = {
    ConnectorAction.CDC_GET_STATUS: CdcSourceArgs(**SOURCE),
    ConnectorAction.CDC_SETUP_RESOURCES: CdcSetupResourcesArgs(source_id="s1", setup={}, require_ssl=True),
    ConnectorAction.CDC_CLEANUP_RESOURCES: CdcSourceArgs(**SOURCE),
    ConnectorAction.CDC_RECREATE_STREAM: CdcRecreateStreamArgs(**SOURCE, default_schema="sales", tables=[]),
    ConnectorAction.CDC_ALTER_TABLES: _ALTER,
    ConnectorAction.CDC_CHECK_PREREQUISITES: CdcCheckPrerequisitesArgs(
        management_mode="posthog", tables=[], setup={}, source_id="s1"
    ),
}


@pytest.mark.parametrize("action", list(_ARGS))
@pytest.mark.parametrize(
    ("error", "code", "expected"),
    [
        pytest.param(EngineConnectionError("connection refused"), SourceErrorCode.CONNECTION_FAILED, True, id="engine"),
        pytest.param(EngineSslError("SSL is required"), SourceErrorCode.SSL_REQUIRED, True, id="engine_ssl"),
        pytest.param(
            BaseSSHTunnelForwarderError("tunnel closed"), SourceErrorCode.SSH_TUNNEL_FAILED, True, id="ssh_tunnel"
        ),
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
    adapter: FakeCdcAdapter, action: ConnectorAction, error: Exception, code: SourceErrorCode, expected: bool
) -> None:
    adapter.error = error

    outcome = _call(action, _ARGS[action])

    assert outcome.result is None and outcome.error is not None
    assert (outcome.error.code, outcome.error.expected) == (code, expected)
    assert outcome.error.user_message == str(error)
    assert outcome.error.exception_type == f"{type(error).__module__}.{type(error).__qualname__}"


@pytest.mark.parametrize("action", list(_ARGS))
def test_a_token_refresh_or_a_missing_store_reaches_the_dispatcher_unclassified(
    adapter: FakeCdcAdapter, action: ConnectorAction
) -> None:
    adapter.error = TokenRefreshRequired(5)
    with pytest.raises(TokenRefreshRequired):
        _call(action, _ARGS[action])
    adapter.error = ImproperlyConfigured("no database")
    with pytest.raises(ImproperlyConfigured):
        _call(action, _ARGS[action])


@pytest.mark.parametrize(
    ("fixable", "error", "code", "message", "expected"),
    [
        pytest.param(
            "Make the user the owner of the table.",
            EngineConnectionError("x"),
            SourceErrorCode.PERMISSION_DENIED,
            "Make the user the owner of the table.",
            True,
            id="customer_can_fix",
        ),
        pytest.param(
            None,
            EngineConnectionError("server closed the connection"),
            SourceErrorCode.CONNECTION_FAILED,
            "server closed the connection",
            True,
            id="connection",
        ),
        pytest.param(
            None,
            RuntimeError("server closed the connection"),
            SourceErrorCode.UNEXPECTED,
            "server closed the connection",
            False,
            id="other",
        ),
    ],
)
def test_adding_a_table_that_cannot_join_says_what_the_customer_can_do(
    adapter: FakeCdcAdapter, fixable: str | None, error: Exception, code: SourceErrorCode, message: str, expected: bool
) -> None:
    adapter.fixable, adapter.error = fixable, error

    outcome = _call(ConnectorAction.CDC_ALTER_TABLES, _ALTER)

    assert outcome.error is not None
    assert (outcome.error.code, outcome.error.user_message, outcome.error.expected) == (code, message, expected)


def test_removing_a_table_uses_the_failure_rules_of_the_other_calls(adapter: FakeCdcAdapter) -> None:
    adapter.fixable, adapter.error = "A fix.", RuntimeError("boom")
    args = CdcAlterTablesArgs(**{**_ALTER.model_dump(), "add": False})

    outcome = _call(ConnectorAction.CDC_ALTER_TABLES, args)

    assert outcome.error is not None
    assert (outcome.error.code, outcome.error.user_message) == (SourceErrorCode.UNEXPECTED, "boom")


@pytest.mark.parametrize("action", list(_ARGS))
def test_a_source_type_without_cdc_is_refused_with_its_message(action: ConnectorAction) -> None:
    def unsupported(source_type: str) -> Any:
        raise CDCUnsupportedSourceTypeError(f"CDC is not supported for source type: {source_type}")

    with (
        patch.dict(SourceRegistry._sources, {SOURCE_TYPE: FakeCdcSource()}),
        patch.object(cdc_actions, "get_cdc_adapter_for_type", unsupported),
    ):
        outcome = _call(action, _ARGS[action])

    assert outcome.error is not None
    assert outcome.error.code == SourceErrorCode.CDC_UNSUPPORTED_SOURCE_TYPE
    assert outcome.error.user_message == f"CDC is not supported for source type: {SOURCE_TYPE}"
    assert not outcome.error.retryable


def test_a_config_that_does_not_parse_is_invalid_input(adapter: FakeCdcAdapter) -> None:
    outcome = _call(ConnectorAction.CDC_GET_STATUS, CdcSourceArgs(**SOURCE), job_inputs={"host": 1})

    assert outcome.error is not None
    assert outcome.error.code == SourceErrorCode.INVALID_INPUT
    assert adapter.calls == []
