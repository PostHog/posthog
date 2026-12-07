from collections.abc import Callable, Iterator
from types import SimpleNamespace
from typing import Any

import pytest
from unittest.mock import patch

from django.core.exceptions import ImproperlyConfigured

from products.warehouse_sources.backend.connector_gateway.codecs import (
    HostChecks,
    decode_accounts,
    decode_connection_metadata,
    decode_credential_check,
    decode_endpoint_permissions,
    decode_host_checks,
    decode_optional_schema,
    decode_preview_result,
    decode_schemas,
)
from products.warehouse_sources.backend.connector_gateway.contract import (
    ACTIONS,
    ActionRequest,
    ConnectorAction,
    GatewayErrorKind,
    ResolvedConfig,
    TeamContext,
    TokenRefreshRequired,
)
from products.warehouse_sources.backend.connector_gateway.source_actions import (
    MAX_PREVIEW_BYTES,
    PREVIEW_TOO_LARGE_MESSAGE,
    SourceActionResult,
    run_source_action,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.common.integration_accounts import (
    IntegrationAccount,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.common.mixins import HostNotAllowedError
from products.warehouse_sources.backend.temporal.data_imports.sources.common.registry import SourceRegistry
from products.warehouse_sources.backend.temporal.data_imports.sources.common.schema import SourceSchema
from products.warehouse_sources.backend.temporal.data_imports.sources.custom.preview_result import PreviewResult
from products.warehouse_sources.backend.types import ExternalDataSourceType

SOURCE_TYPE = "GatewayFake"
SOURCE_ACTIONS = [action for action in ConnectorAction if str(action).startswith("source.")]


def _schema(name: str, description: str | None = None, **values: Any) -> SourceSchema:
    return SourceSchema(name=name, supports_incremental=False, supports_append=False, description=description, **values)


class FakeSource:
    """Each method returns what it was called with, so that a result shows the arguments the handler passed."""

    source_type = SOURCE_TYPE

    def parse_config(self, job_inputs: dict[str, Any]) -> SimpleNamespace:
        return SimpleNamespace(**job_inputs)

    def get_non_retryable_errors(self) -> dict[str, str | None]:
        return {"password authentication failed": None}

    def validate_credentials(
        self, config: Any, team_id: int, schema_name: str | None = None, api_version: str | None = None, **extra: Any
    ) -> tuple[bool, str | None]:
        return config.valid, f"{team_id}|{schema_name}|{api_version}|{sorted(extra.items())}"

    def validate_credentials_for_access_method(
        self,
        config: Any,
        team_id: int,
        access_method: str,
        schema_name: str | None = None,
        api_version: str | None = None,
        require_ssl: bool = False,
    ) -> tuple[bool, str | None]:
        return True, f"{access_method}|{schema_name}|{api_version}|{require_ssl}"

    def get_schemas(
        self,
        config: Any,
        team_id: int,
        with_counts: bool = False,
        names: list[str] | None = None,
        force_refresh: bool = False,
        api_version: str | None = None,
    ) -> list[SourceSchema]:
        return [_schema(name, f"{force_refresh}|{api_version}") for name in names or ["everything"]]

    def describe_pinned_schema(
        self, config: Any, team_id: int, name: str, schema_metadata: dict[str, Any]
    ) -> SourceSchema | None:
        return _schema(name, schema_metadata=dict(schema_metadata)) if schema_metadata else None

    def get_endpoint_permissions(
        self, config: Any, team_id: int, endpoints: list[str], api_version: str | None = None
    ) -> dict[str, str | None]:
        return {endpoint: None if endpoint != "denied" else f"no access on {api_version}" for endpoint in endpoints}

    def get_connection_metadata(self, config: Any, team_id: int, require_ssl: bool = False) -> dict[str, Any]:
        return {"ssl": require_ssl, "team": team_id}

    def ssh_tunnel_is_valid(self, config: Any, team_id: int) -> tuple[bool, str | None]:
        return config.ssh_ok, None if config.ssh_ok else "SSH tunnel host is required"

    def is_database_host_valid(
        self,
        host: str,
        team_id: int,
        using_ssh_tunnel: bool = False,
        *,
        port: int | None = None,
        source_type: str | None = None,
    ) -> tuple[bool, str | None]:
        return host != "private.example.com", f"{host}|{using_ssh_tunnel}|{port}|{source_type}"

    def get_oauth_accounts(
        self, integration_id: int, team_id: int, search: str | None = None
    ) -> list[IntegrationAccount]:
        return [IntegrationAccount(value=str(integration_id), display_name=f"{search}", badges=("Active",))]

    def get_credential_accounts(
        self, config: Any, team_id: int, api_version: str | None = None
    ) -> list[IntegrationAccount]:
        return [IntegrationAccount(value="acct", display_name=f"{api_version}", group=config.host)]

    def preview_resource(
        self, config: Any, team_id: int, resource_name: str, max_rows: int = 10, *, owner_user_id: int | None = None
    ) -> PreviewResult:
        return PreviewResult(
            rows=[{"resource": resource_name, "owner": owner_user_id}] * max_rows,
            row_count=max_rows,
            columns=[{"name": "resource", "type": "string"}],
            error=None,
        )


class BareSource:
    source_type = SOURCE_TYPE

    def parse_config(self, job_inputs: dict[str, Any]) -> SimpleNamespace:
        return SimpleNamespace(**job_inputs)

    def get_non_retryable_errors(self) -> dict[str, str | None]:
        return {}


@pytest.fixture
def registered_source() -> Iterator[Callable[[Any], None]]:
    with patch.dict(SourceRegistry._sources) as sources:

        def register(source: Any) -> None:
            sources[SOURCE_TYPE] = source

        yield register


def _call(action: ConnectorAction, args: dict[str, Any], **job_inputs: Any) -> SourceActionResult:
    inputs = {"valid": True, "ssh_ok": True, "host": "db.example.com", **job_inputs}
    request = ActionRequest(
        request_id="req-1",
        action=action,
        team=TeamContext(team_id=7, organization_id="org-1", region="us", managed_warehouse_target=None),
        config=ResolvedConfig(source_type=SOURCE_TYPE, job_inputs=inputs, integrations=[], api_version="pinned"),
        args=args,
        deadline_seconds=ACTIONS[action].timeout_seconds,
    )
    return run_source_action(request)


SSH_FAILURE = (False, "SSH tunnel host is required")
ALL_ACTIONS_CASES = [
    pytest.param(
        ConnectorAction.SOURCE_VALIDATE_CREDENTIALS,
        {"schema_name": "orders"},
        {},
        decode_credential_check,
        (True, "7|orders|pinned|[]"),
        id="validate_uses_the_pin_of_the_config",
    ),
    pytest.param(
        ConnectorAction.SOURCE_VALIDATE_CREDENTIALS,
        {"api_version": "explicit", "source_id": "s1", "owner_user_id": 3},
        {},
        decode_credential_check,
        (True, "7|None|explicit|[('owner_user_id', 3), ('source_id', 's1')]"),
        id="validate_passes_the_custom_source_arguments_only_when_set",
    ),
    pytest.param(
        ConnectorAction.SOURCE_VALIDATE_CREDENTIALS,
        {},
        {"valid": False},
        decode_credential_check,
        (False, "7|None|pinned|[]"),
        id="a_rejection_is_a_result_not_an_error",
    ),
    pytest.param(
        ConnectorAction.SOURCE_VALIDATE_CREDENTIALS,
        {"access_method": "warehouse", "schema_name": "orders", "require_ssl": True},
        {},
        decode_credential_check,
        (True, "warehouse|orders|pinned|True"),
        id="validate_for_an_access_method",
    ),
    pytest.param(
        ConnectorAction.SOURCE_GET_SCHEMAS,
        {"names": ["orders"], "force_refresh": True, "api_version": "explicit"},
        {},
        decode_schemas,
        [_schema("orders", "True|explicit")],
        id="schemas",
    ),
    pytest.param(
        ConnectorAction.SOURCE_GET_SCHEMAS,
        {},
        {},
        decode_schemas,
        [_schema("everything", "False|pinned")],
        id="schemas_use_the_pin_of_the_config",
    ),
    pytest.param(
        ConnectorAction.SOURCE_DESCRIBE_PINNED_SCHEMA,
        {"name": "orders", "schema_metadata": {"source_repository": "acme/shop"}},
        {},
        decode_optional_schema,
        _schema("orders", schema_metadata={"source_repository": "acme/shop"}),
        id="a_pinned_schema",
    ),
    pytest.param(
        ConnectorAction.SOURCE_DESCRIBE_PINNED_SCHEMA,
        {"name": "orders", "schema_metadata": {}},
        {},
        decode_optional_schema,
        None,
        id="no_pinned_schema",
    ),
    pytest.param(
        ConnectorAction.SOURCE_GET_ENDPOINT_PERMISSIONS,
        {"endpoints": ["orders", "denied"]},
        {},
        decode_endpoint_permissions,
        {"orders": None, "denied": "no access on pinned"},
        id="endpoint_permissions",
    ),
    pytest.param(
        ConnectorAction.SOURCE_GET_ENDPOINT_PERMISSIONS,
        {"endpoints": ["denied"]},
        {},
        decode_endpoint_permissions,
        {"denied": "no access on pinned"},
        id="endpoint_permissions_use_the_pin_of_the_config",
    ),
    pytest.param(
        ConnectorAction.SOURCE_GET_CONNECTION_METADATA,
        {"require_ssl": True},
        {},
        decode_connection_metadata,
        {"ssl": True, "team": 7},
        id="connection_metadata",
    ),
    pytest.param(
        ConnectorAction.SOURCE_HOST_CHECKS,
        {"port": 5432, "source_type": "Postgres"},
        {},
        decode_host_checks,
        HostChecks(ssh_tunnel=(True, None), host=(True, "db.example.com|False|5432|Postgres")),
        id="host_checks_use_the_host_of_the_config",
    ),
    pytest.param(
        ConnectorAction.SOURCE_HOST_CHECKS,
        {"host": "private.example.com", "using_ssh_tunnel": True},
        {},
        decode_host_checks,
        HostChecks(ssh_tunnel=(True, None), host=(False, "private.example.com|True|None|None")),
        id="a_rejected_host",
    ),
    pytest.param(
        ConnectorAction.SOURCE_HOST_CHECKS,
        {},
        {"ssh_ok": False},
        decode_host_checks,
        HostChecks(ssh_tunnel=SSH_FAILURE, host=None),
        id="a_failed_tunnel_check_ends_the_checks",
    ),
    pytest.param(
        ConnectorAction.SOURCE_HOST_CHECKS,
        {"check_ssh_tunnel": False},
        {"ssh_ok": False},
        decode_host_checks,
        HostChecks(ssh_tunnel=None, host=(True, "db.example.com|False|None|None")),
        id="the_tunnel_check_can_be_skipped",
    ),
    pytest.param(
        ConnectorAction.SOURCE_LIST_OAUTH_ACCOUNTS,
        {"integration_id": 4, "search": "acme"},
        {},
        decode_accounts,
        [IntegrationAccount(value="4", display_name="acme", badges=("Active",))],
        id="oauth_accounts",
    ),
    pytest.param(
        ConnectorAction.SOURCE_LIST_CREDENTIAL_ACCOUNTS,
        {},
        {},
        decode_accounts,
        [IntegrationAccount(value="acct", display_name="pinned", group="db.example.com")],
        id="credential_accounts",
    ),
    pytest.param(
        ConnectorAction.SOURCE_PREVIEW_RESOURCE,
        {"resource_name": "users", "max_rows": 2, "owner_user_id": 9},
        {},
        decode_preview_result,
        PreviewResult(
            rows=[{"resource": "users", "owner": 9}] * 2,
            row_count=2,
            columns=[{"name": "resource", "type": "string"}],
            error=None,
        ),
        id="preview",
    ),
]


@pytest.mark.parametrize(("action", "args", "job_inputs", "decode", "expected"), ALL_ACTIONS_CASES)
def test_a_handler_runs_the_source_method_with_the_args_and_returns_the_encoded_result(
    registered_source: Callable[[Any], None],
    action: ConnectorAction,
    args: dict[str, Any],
    job_inputs: dict[str, Any],
    decode: Callable[[Any], Any],
    expected: Any,
) -> None:
    registered_source(FakeSource())

    response = _call(action, args, **job_inputs)

    assert response.failure is None, response.failure
    assert decode(response.result) == expected


def test_every_source_action_is_covered_by_the_cases() -> None:
    assert {case.values[0] for case in ALL_ACTIONS_CASES} == set(SOURCE_ACTIONS)


@pytest.mark.parametrize(
    ("action", "args"),
    [
        (ConnectorAction.SOURCE_LIST_OAUTH_ACCOUNTS, {"integration_id": 4}),
        (ConnectorAction.SOURCE_LIST_CREDENTIAL_ACCOUNTS, {}),
        (ConnectorAction.SOURCE_PREVIEW_RESOURCE, {"resource_name": "users"}),
    ],
)
def test_a_source_without_the_method_raises_not_implemented_for_the_web_process_to_handle(
    registered_source: Callable[[Any], None], action: ConnectorAction, args: dict[str, Any]
) -> None:
    registered_source(BareSource())

    error = _call(action, args).failure

    assert error is not None
    assert (error.kind, error.exception_type) == (GatewayErrorKind.SOURCE_ERROR, "builtins.NotImplementedError")


def test_a_source_without_connection_metadata_returns_none(registered_source: Callable[[Any], None]) -> None:
    registered_source(BareSource())

    response = _call(ConnectorAction.SOURCE_GET_CONNECTION_METADATA, {})

    assert response.failure is None and decode_connection_metadata(response.result) is None


def test_a_source_without_an_access_method_check_raises_type_error(registered_source: Callable[[Any], None]) -> None:
    registered_source(BareSource())

    error = _call(ConnectorAction.SOURCE_VALIDATE_CREDENTIALS, {"access_method": "warehouse"}).failure

    assert error is not None
    assert (error.kind, error.exception_type) == (GatewayErrorKind.SOURCE_ERROR, "builtins.TypeError")


@pytest.mark.parametrize(
    ("error", "kind", "exception_type", "expected"),
    [
        pytest.param(
            ValueError("password authentication failed for user 'x'"),
            GatewayErrorKind.SOURCE_ERROR,
            "builtins.ValueError",
            True,
            id="a_known_customer_error_is_expected",
        ),
        pytest.param(OSError("connection reset"), GatewayErrorKind.SOURCE_ERROR, "builtins.OSError", False, id="other"),
        pytest.param(
            HostNotAllowedError("host resolves to a private address"),
            GatewayErrorKind.HOST_NOT_ALLOWED,
            "products.warehouse_sources.backend.temporal.data_imports.sources.common.mixins.HostNotAllowedError",
            True,
            id="host_guard",
        ),
        pytest.param(
            ImproperlyConfigured("settings.DATABASES is improperly configured"),
            GatewayErrorKind.INTERNAL,
            "django.core.exceptions.ImproperlyConfigured",
            False,
            id="database_use",
        ),
    ],
)
def test_a_source_exception_keeps_its_class_and_text_in_the_error(
    registered_source: Callable[[Any], None],
    error: Exception,
    kind: GatewayErrorKind,
    exception_type: str,
    expected: bool,
) -> None:
    class Failing(FakeSource):
        def validate_credentials(self, *args: Any, **kwargs: Any) -> tuple[bool, str | None]:
            raise error

    registered_source(Failing())

    response = _call(ConnectorAction.SOURCE_VALIDATE_CREDENTIALS, {})

    assert response.failure is not None
    assert (response.failure.kind, response.failure.exception_type, response.failure.expected) == (
        kind,
        exception_type,
        expected,
    )
    assert str(error) in response.failure.message


def test_a_token_refresh_inside_a_wrapping_exception_asks_django_to_refresh(
    registered_source: Callable[[Any], None],
) -> None:
    class Failing(FakeSource):
        def get_schemas(self, *args: Any, **kwargs: Any) -> list[SourceSchema]:
            try:
                raise TokenRefreshRequired(5)
            except TokenRefreshRequired as refresh:
                raise RuntimeError("the vendor call failed") from refresh

    registered_source(Failing())

    response = _call(ConnectorAction.SOURCE_GET_SCHEMAS, {})

    assert response.failure is not None
    assert response.failure.kind == GatewayErrorKind.TOKEN_REFRESH_REQUIRED


@pytest.mark.parametrize(
    ("action", "args", "job_inputs", "source_type"),
    [
        pytest.param(
            ConnectorAction.SOURCE_GET_SCHEMAS, {"names": "orders"}, {}, SOURCE_TYPE, id="arg_of_the_wrong_type"
        ),
        pytest.param(ConnectorAction.SOURCE_LIST_OAUTH_ACCOUNTS, {}, {}, SOURCE_TYPE, id="missing_required_arg"),
        pytest.param(ConnectorAction.SOURCE_GET_SCHEMAS, {}, {}, "NoSuchSource", id="unknown_source_type"),
    ],
)
def test_a_request_the_worker_cannot_serve_is_a_bad_request(
    registered_source: Callable[[Any], None],
    action: ConnectorAction,
    args: dict[str, Any],
    job_inputs: dict[str, Any],
    source_type: str,
) -> None:
    registered_source(FakeSource())
    request = ActionRequest(
        request_id="req-1",
        action=action,
        team=TeamContext(team_id=7, organization_id="org-1", region="us", managed_warehouse_target=None),
        config=ResolvedConfig(source_type=source_type, job_inputs=job_inputs, integrations=[], api_version=None),
        args=args,
        deadline_seconds=ACTIONS[action].timeout_seconds,
    )

    response = run_source_action(request)

    assert response.failure is not None
    assert response.failure.kind == GatewayErrorKind.BAD_REQUEST


def test_the_account_list_needs_no_parsed_config(registered_source: Callable[[Any], None]) -> None:
    class NoConfigYet(FakeSource):
        def parse_config(self, job_inputs: dict[str, Any]) -> SimpleNamespace:
            raise ValueError("instagram_account_id is required")

    registered_source(NoConfigYet())

    listed = _call(ConnectorAction.SOURCE_LIST_OAUTH_ACCOUNTS, {"integration_id": 4})
    discovered = _call(ConnectorAction.SOURCE_GET_SCHEMAS, {})

    assert listed.failure is None
    assert discovered.failure is not None and discovered.failure.kind == GatewayErrorKind.BAD_REQUEST


@pytest.mark.parametrize(
    ("action", "args", "refused"),
    [
        pytest.param(ConnectorAction.SOURCE_VALIDATE_CREDENTIALS, {}, True, id="validation_adopts_the_secrets"),
        pytest.param(ConnectorAction.SOURCE_PREVIEW_RESOURCE, {"resource_name": "users"}, True, id="preview"),
        pytest.param(ConnectorAction.SOURCE_GET_SCHEMAS, {}, False, id="schema_discovery_reads_no_row"),
    ],
)
def test_a_custom_source_with_an_oauth2_pointer_is_refused_only_where_the_row_is_needed(
    registered_source: Callable[[Any], None], action: ConnectorAction, args: dict[str, Any], refused: bool
) -> None:
    custom = FakeSource()
    custom.source_type = ExternalDataSourceType.CUSTOM
    registered_source(custom)

    response = _call(action, args, auth_oauth2_integration_id="3f2c")

    assert (response.failure is not None) is refused
    if refused:
        assert response.failure is not None and response.failure.kind == GatewayErrorKind.BAD_REQUEST


def test_a_preview_over_the_response_limit_returns_a_message_instead_of_the_rows(
    registered_source: Callable[[Any], None],
) -> None:
    class HugePreview(FakeSource):
        def preview_resource(self, *args: Any, **kwargs: Any) -> PreviewResult:
            rows = [{"blob": "x" * MAX_PREVIEW_BYTES}]
            return PreviewResult(rows=rows, row_count=1, columns=[{"name": "blob", "type": "string"}], error=None)

    registered_source(HugePreview())

    response = _call(ConnectorAction.SOURCE_PREVIEW_RESOURCE, {"resource_name": "users"})

    assert response.failure is None
    assert decode_preview_result(response.result) == PreviewResult(
        rows=[], row_count=0, columns=[], error=PREVIEW_TOO_LARGE_MESSAGE
    )
