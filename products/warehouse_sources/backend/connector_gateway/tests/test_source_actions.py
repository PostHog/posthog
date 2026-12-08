from collections.abc import Callable, Iterator
from types import SimpleNamespace
from typing import Any

import pytest
from unittest.mock import patch

from products.warehouse_sources.backend.connector_gateway.contract import (
    ACTIONS,
    AccountKind,
    ActionArgs,
    ConnectionMetadataArgs,
    ConnectionMetadataResult,
    ConnectorAction,
    DescribeSchemaArgs,
    DiscoverSchemasArgs,
    EndpointPermissionsArgs,
    ListAccountsArgs,
    PreviewResourceArgs,
    PreviewResourceResult,
    ResolvedConfig,
    SourceErrorCode,
    TeamContext,
    TokenRefreshRequired,
    ValidateArgs,
    ValidateResult,
    build_request,
)
from products.warehouse_sources.backend.connector_gateway.source_actions import (
    MAX_PREVIEW_BYTES,
    PREVIEW_TOO_LARGE_MESSAGE,
    SourceActionOutcome,
    run_source_action,
)
from products.warehouse_sources.backend.connector_gateway.source_models import (
    accounts_from_contract,
    preview_from_contract,
    schema_from_contract,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.common.integration_accounts import (
    IntegrationAccount,
    IntegrationAccountListingError,
)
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

    def is_unreachable_validation_error(self, error: str) -> bool:
        return "unreachable" in error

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

    def is_unreachable_validation_error(self, error: str) -> bool:
        return False


@pytest.fixture
def registered_source() -> Iterator[Callable[[Any], None]]:
    with patch.dict(SourceRegistry._sources) as sources:

        def register(source: Any) -> None:
            sources[SOURCE_TYPE] = source

        yield register


def _call(
    action: ConnectorAction,
    args: ActionArgs | None = None,
    *,
    source_type: str = SOURCE_TYPE,
    api_version: str | None = "pinned",
    **job_inputs: Any,
) -> SourceActionOutcome:
    inputs = {"valid": True, "host": "db.example.com", **job_inputs}
    request = build_request(
        action=action,
        args=args if args is not None else ACTIONS[action].args_model(),
        request_id="req-1",
        team=TeamContext(team_id=7, organization_id="org-1", region="us"),
        config=ResolvedConfig(source_type=source_type, job_inputs=inputs, api_version=api_version),
    )
    return run_source_action(request)


ALL_ACTIONS_CASES = [
    pytest.param(
        ConnectorAction.SOURCE_VALIDATE,
        ValidateArgs(schema_name="orders"),
        {},
        lambda r: (r.valid, r.message),
        (True, "7|orders|pinned|[]"),
        id="validate_uses_the_pin_of_the_config",
    ),
    pytest.param(
        ConnectorAction.SOURCE_VALIDATE,
        ValidateArgs(source_id="s1", owner_user_id=3),
        {},
        lambda r: (r.valid, r.message),
        (True, "7|None|pinned|[('owner_user_id', 3), ('source_id', 's1')]"),
        id="validate_passes_the_custom_source_arguments_only_when_set",
    ),
    pytest.param(
        ConnectorAction.SOURCE_VALIDATE,
        ValidateArgs(),
        {"valid": False},
        lambda r: (r.valid, r.message),
        (False, "7|None|pinned|[]"),
        id="a_rejection_is_a_result_not_an_error",
    ),
    pytest.param(
        ConnectorAction.SOURCE_VALIDATE,
        ValidateArgs(access_method="warehouse", schema_name="orders", require_ssl=True),
        {},
        lambda r: (r.valid, r.message),
        (True, "warehouse|orders|pinned|True"),
        id="validate_for_an_access_method",
    ),
    pytest.param(
        ConnectorAction.SOURCE_DISCOVER_SCHEMAS,
        DiscoverSchemasArgs(names=["orders"], force_refresh=True),
        {},
        lambda r: [schema_from_contract(schema) for schema in r.schemas],
        [_schema("orders", "True|pinned")],
        id="schemas",
    ),
    pytest.param(
        ConnectorAction.SOURCE_DISCOVER_SCHEMAS,
        DiscoverSchemasArgs(),
        {},
        lambda r: [schema_from_contract(schema) for schema in r.schemas],
        [_schema("everything", "False|pinned")],
        id="schemas_use_the_pin_of_the_config",
    ),
    pytest.param(
        ConnectorAction.SOURCE_DESCRIBE_SCHEMA,
        DescribeSchemaArgs(name="orders", schema_metadata={"source_repository": "acme/shop"}),
        {},
        lambda r: schema_from_contract(r.source_schema) if r.source_schema else None,
        _schema("orders", schema_metadata={"source_repository": "acme/shop"}),
        id="a_pinned_schema",
    ),
    pytest.param(
        ConnectorAction.SOURCE_DESCRIBE_SCHEMA,
        DescribeSchemaArgs(name="orders", schema_metadata={}),
        {},
        lambda r: r.source_schema,
        None,
        id="no_pinned_schema",
    ),
    pytest.param(
        ConnectorAction.SOURCE_GET_ENDPOINT_PERMISSIONS,
        EndpointPermissionsArgs(endpoints=["orders", "denied"]),
        {},
        lambda r: r.permissions,
        {"orders": None, "denied": "no access on pinned"},
        id="endpoint_permissions_use_the_pin_of_the_config",
    ),
    pytest.param(
        ConnectorAction.SOURCE_GET_CONNECTION_METADATA,
        ConnectionMetadataArgs(require_ssl=True),
        {},
        lambda r: r.metadata,
        {"ssl": True, "team": 7},
        id="connection_metadata",
    ),
    pytest.param(
        ConnectorAction.SOURCE_LIST_ACCOUNTS,
        ListAccountsArgs(kind=AccountKind.OAUTH, integration_id=4, search="acme"),
        {},
        lambda r: accounts_from_contract(r.accounts),
        [IntegrationAccount(value="4", display_name="acme", badges=("Active",))],
        id="oauth_accounts",
    ),
    pytest.param(
        ConnectorAction.SOURCE_LIST_ACCOUNTS,
        ListAccountsArgs(kind=AccountKind.CREDENTIAL),
        {},
        lambda r: accounts_from_contract(r.accounts),
        [IntegrationAccount(value="acct", display_name="pinned", group="db.example.com")],
        id="credential_accounts",
    ),
    pytest.param(
        ConnectorAction.SOURCE_PREVIEW_RESOURCE,
        PreviewResourceArgs(resource_name="users", max_rows=2, owner_user_id=9),
        {},
        lambda r: preview_from_contract(r),
        PreviewResult(
            rows=[{"resource": "users", "owner": 9}] * 2,
            row_count=2,
            columns=[{"name": "resource", "type": "string"}],
            error=None,
        ),
        id="preview",
    ),
]


@pytest.mark.parametrize(("action", "args", "job_inputs", "read", "expected"), ALL_ACTIONS_CASES)
def test_an_action_runs_the_source_method_with_the_args_and_returns_the_result_model(
    registered_source: Callable[[Any], None],
    action: ConnectorAction,
    args: ActionArgs,
    job_inputs: dict[str, Any],
    read: Callable[[Any], Any],
    expected: Any,
) -> None:
    registered_source(FakeSource())

    outcome = _call(action, args, **job_inputs)

    assert outcome.error is None
    assert type(outcome.result) is ACTIONS[action].result_model
    assert read(outcome.result) == expected


def test_every_source_action_is_covered_by_the_cases() -> None:
    assert {case.values[0] for case in ALL_ACTIONS_CASES} == set(SOURCE_ACTIONS)


@pytest.mark.parametrize(
    ("message", "unreachable"),
    [("the host is unreachable", True), ("the password is wrong", False)],
)
def test_a_rejected_validation_says_whether_only_the_network_path_failed(
    registered_source: Callable[[Any], None], message: str, unreachable: bool
) -> None:
    class Rejecting(FakeSource):
        def validate_credentials(self, *args: Any, **kwargs: Any) -> tuple[bool, str | None]:
            return False, message

    registered_source(Rejecting())

    result = _call(ConnectorAction.SOURCE_VALIDATE).result

    assert isinstance(result, ValidateResult)
    assert (result.valid, result.message, result.unreachable) == (False, message, unreachable)


@pytest.mark.parametrize(
    ("action", "args", "code", "message"),
    [
        pytest.param(
            ConnectorAction.SOURCE_LIST_ACCOUNTS,
            ListAccountsArgs(kind=AccountKind.OAUTH, integration_id=4),
            SourceErrorCode.NOT_SUPPORTED,
            f"Source type {SOURCE_TYPE} does not support listing OAuth accounts",
            id="oauth_accounts",
        ),
        pytest.param(
            ConnectorAction.SOURCE_LIST_ACCOUNTS,
            ListAccountsArgs(kind=AccountKind.CREDENTIAL),
            SourceErrorCode.NOT_SUPPORTED,
            f"Source type {SOURCE_TYPE} does not support listing accounts from credentials",
            id="credential_accounts",
        ),
        pytest.param(
            ConnectorAction.SOURCE_PREVIEW_RESOURCE,
            PreviewResourceArgs(resource_name="users"),
            SourceErrorCode.NOT_SUPPORTED,
            f"Preview is not supported for source type '{SOURCE_TYPE}'.",
            id="preview",
        ),
    ],
)
def test_a_source_without_the_method_answers_with_the_not_supported_message_of_the_view(
    registered_source: Callable[[Any], None],
    action: ConnectorAction,
    args: ActionArgs,
    code: SourceErrorCode,
    message: str,
) -> None:
    registered_source(BareSource())

    outcome = _call(action, args)

    assert outcome.error is not None
    assert (outcome.error.code, outcome.error.user_message, outcome.error.http_status) == (code, message, 400)


def test_a_source_without_connection_metadata_gives_none(registered_source: Callable[[Any], None]) -> None:
    registered_source(BareSource())

    result = _call(ConnectorAction.SOURCE_GET_CONNECTION_METADATA).result

    assert isinstance(result, ConnectionMetadataResult)
    assert result.metadata is None


def test_a_source_without_an_access_method_check_is_an_invalid_check(registered_source: Callable[[Any], None]) -> None:
    registered_source(BareSource())

    outcome = _call(ConnectorAction.SOURCE_VALIDATE, ValidateArgs(access_method="warehouse"))

    assert outcome.error is not None
    assert outcome.error.code == SourceErrorCode.INVALID_CREDENTIALS
    assert outcome.error.exception_type == "builtins.TypeError"


@pytest.mark.parametrize(
    ("action", "args", "raised", "code"),
    [
        pytest.param(
            ConnectorAction.SOURCE_VALIDATE,
            ValidateArgs(),
            RuntimeError("boom"),
            SourceErrorCode.INVALID_CREDENTIALS,
            id="validate",
        ),
        pytest.param(
            ConnectorAction.SOURCE_DISCOVER_SCHEMAS,
            DiscoverSchemasArgs(),
            OSError("connection timed out"),
            SourceErrorCode.CONNECTION_TIMEOUT,
            id="discover",
        ),
        pytest.param(
            ConnectorAction.SOURCE_DESCRIBE_SCHEMA,
            DescribeSchemaArgs(name="orders", schema_metadata={"a": 1}),
            OSError("no route to host"),
            SourceErrorCode.HOST_UNREACHABLE,
            id="describe",
        ),
        pytest.param(
            ConnectorAction.SOURCE_GET_ENDPOINT_PERMISSIONS,
            EndpointPermissionsArgs(endpoints=["a"]),
            RuntimeError("forbidden"),
            SourceErrorCode.PERMISSION_DENIED,
            id="permissions",
        ),
        pytest.param(
            ConnectorAction.SOURCE_GET_CONNECTION_METADATA,
            ConnectionMetadataArgs(),
            RuntimeError("password authentication failed"),
            SourceErrorCode.INVALID_CREDENTIALS,
            id="metadata",
        ),
        pytest.param(
            ConnectorAction.SOURCE_LIST_ACCOUNTS,
            ListAccountsArgs(kind=AccountKind.OAUTH, integration_id=4),
            IntegrationAccountListingError("Reconnect the integration."),
            SourceErrorCode.ACCOUNT_LISTING_FAILED,
            id="oauth_accounts",
        ),
        pytest.param(
            ConnectorAction.SOURCE_PREVIEW_RESOURCE,
            PreviewResourceArgs(resource_name="users"),
            ValueError("Manifest has no resources"),
            SourceErrorCode.INVALID_INPUT,
            id="preview",
        ),
    ],
)
def test_a_failure_of_the_source_method_is_classified_by_the_rules_of_its_action(
    registered_source: Callable[[Any], None],
    action: ConnectorAction,
    args: ActionArgs,
    raised: Exception,
    code: SourceErrorCode,
) -> None:
    class Failing(FakeSource):
        def _fail(self, *args: Any, **kwargs: Any) -> Any:
            raise raised

        validate_credentials = _fail
        get_schemas = _fail
        describe_pinned_schema = _fail
        get_endpoint_permissions = _fail
        get_connection_metadata = _fail
        get_oauth_accounts = _fail
        preview_resource = _fail

    registered_source(Failing())

    outcome = _call(action, args)

    assert outcome.result is None
    assert outcome.error is not None and outcome.error.code == code


def test_an_exception_that_no_rule_names_reaches_the_dispatcher(registered_source: Callable[[Any], None]) -> None:
    class Failing(FakeSource):
        def get_oauth_accounts(self, *args: Any, **kwargs: Any) -> list[IntegrationAccount]:
            raise RuntimeError("internal bug")

    registered_source(Failing())

    with pytest.raises(RuntimeError, match="internal bug"):
        _call(ConnectorAction.SOURCE_LIST_ACCOUNTS, ListAccountsArgs(kind=AccountKind.OAUTH, integration_id=4))


def test_a_token_refresh_that_a_connector_asks_for_is_raised_for_django(
    registered_source: Callable[[Any], None],
) -> None:
    class NeedsRefresh(FakeSource):
        def get_schemas(self, *args: Any, **kwargs: Any) -> list[SourceSchema]:
            raise TokenRefreshRequired(5)

    registered_source(NeedsRefresh())

    with pytest.raises(TokenRefreshRequired) as raised:
        _call(ConnectorAction.SOURCE_DISCOVER_SCHEMAS)

    assert raised.value.integration_id == 5


def test_an_unknown_source_type_is_invalid_input(registered_source: Callable[[Any], None]) -> None:
    registered_source(FakeSource())

    outcome = _call(ConnectorAction.SOURCE_DISCOVER_SCHEMAS, source_type="NoSuchSource")

    assert outcome.error is not None
    assert (outcome.error.code, outcome.error.user_message) == (
        SourceErrorCode.INVALID_INPUT,
        "Unknown source type: NoSuchSource",
    )


def test_the_credential_account_list_asks_for_a_complete_form_when_the_config_does_not_parse(
    registered_source: Callable[[Any], None],
) -> None:
    class NoConfigYet(FakeSource):
        def parse_config(self, job_inputs: dict[str, Any]) -> SimpleNamespace:
            raise ValueError("instagram_account_id is required")

    registered_source(NoConfigYet())

    outcome = _call(ConnectorAction.SOURCE_LIST_ACCOUNTS, ListAccountsArgs(kind=AccountKind.CREDENTIAL))

    assert outcome.error is not None
    assert (outcome.error.code, outcome.error.user_message, outcome.error.http_status) == (
        SourceErrorCode.INVALID_INPUT,
        "Fill in the credentials above to list accounts.",
        400,
    )
    assert "instagram_account_id" in outcome.error.detail


def test_the_oauth_account_list_needs_no_parsed_config(registered_source: Callable[[Any], None]) -> None:
    class NoConfigYet(FakeSource):
        def parse_config(self, job_inputs: dict[str, Any]) -> SimpleNamespace:
            raise ValueError("instagram_account_id is required")

    registered_source(NoConfigYet())

    listed = _call(ConnectorAction.SOURCE_LIST_ACCOUNTS, ListAccountsArgs(kind=AccountKind.OAUTH, integration_id=4))
    discovered = _call(ConnectorAction.SOURCE_DISCOVER_SCHEMAS)

    assert listed.error is None
    assert discovered.error is not None and discovered.error.code == SourceErrorCode.INVALID_INPUT


@pytest.mark.parametrize(
    ("action", "args", "refused"),
    [
        pytest.param(ConnectorAction.SOURCE_VALIDATE, ValidateArgs(), True, id="validation_adopts_the_secrets"),
        pytest.param(
            ConnectorAction.SOURCE_PREVIEW_RESOURCE, PreviewResourceArgs(resource_name="users"), True, id="preview"
        ),
        pytest.param(
            ConnectorAction.SOURCE_DISCOVER_SCHEMAS, DiscoverSchemasArgs(), False, id="discovery_reads_no_row"
        ),
    ],
)
def test_a_custom_source_with_an_oauth2_pointer_is_refused_only_where_the_row_is_needed(
    registered_source: Callable[[Any], None], action: ConnectorAction, args: ActionArgs, refused: bool
) -> None:
    custom = FakeSource()
    custom.source_type = ExternalDataSourceType.CUSTOM
    registered_source(custom)

    outcome = _call(action, args, auth_oauth2_integration_id="3f2c")

    assert (outcome.error is not None) is refused
    if refused:
        assert outcome.error is not None and outcome.error.code == SourceErrorCode.NOT_SUPPORTED


@pytest.mark.parametrize(
    "character, count",
    [
        ("x", MAX_PREVIEW_BYTES),
        # Three UTF-8 bytes per character: the character count stays below the limit, the byte count does not.
        ("世", MAX_PREVIEW_BYTES // 3 + 1),
        # Four UTF-8 bytes per character.
        ("😀", MAX_PREVIEW_BYTES // 4 + 1),
    ],
)
def test_a_preview_over_the_response_limit_returns_a_message_instead_of_the_rows(
    registered_source: Callable[[Any], None], character: str, count: int
) -> None:
    class HugePreview(FakeSource):
        def preview_resource(self, *args: Any, **kwargs: Any) -> PreviewResult:
            rows = [{"blob": character * count}]
            return PreviewResult(rows=rows, row_count=1, columns=[{"name": "blob", "type": "string"}], error=None)

    registered_source(HugePreview())

    outcome = _call(ConnectorAction.SOURCE_PREVIEW_RESOURCE, PreviewResourceArgs(resource_name="users"))

    assert outcome.error is None
    assert outcome.result == PreviewResourceResult(rows=[], row_count=0, columns=[], error=PREVIEW_TOO_LARGE_MESSAGE)
