from typing import Any

import pytest
from unittest.mock import MagicMock, patch

from parameterized import parameterized

from products.batch_exports.backend.facade.contracts import DestinationTestStep, DestinationTestStepResult
from products.warehouse_sources.backend.connector_gateway import destination_checks
from products.warehouse_sources.backend.connector_gateway.executor import LocalExecutor, get_executor
from products.warehouse_sources.backend.facade import connector_executor as connector_executor_facade
from products.warehouse_sources.backend.temporal.data_imports.sources.common.base import (
    ExternalWebhookInfo,
    WebhookCreationResult,
    WebhookDeletionResult,
    WebhookSyncResult,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.common.config import Config
from products.warehouse_sources.backend.temporal.data_imports.sources.common.integration_accounts import (
    IntegrationAccount,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.common.registry import SourceRegistry
from products.warehouse_sources.backend.temporal.data_imports.sources.common.schema import SourceSchema
from products.warehouse_sources.backend.temporal.data_imports.sources.custom.source import (
    PREVIEW_DEFAULT_ROWS,
    PreviewResult,
)
from products.warehouse_sources.backend.types import ExternalDataSourceType

SOURCE_TYPE = ExternalDataSourceType.STRIPE
TEAM_ID = 7
CONFIG = Config()
SCHEMA = SourceSchema(name="orders", supports_incremental=True, supports_append=False)
ACCOUNT = IntegrationAccount(value="123", display_name="Main account")
WEBHOOK_URL = "https://webhooks.example.com/public/webhooks/dwh/abc"
PREVIEW = PreviewResult(rows=[{"id": 1}], row_count=1, columns=[{"name": "id", "type": "integer"}], error=None)


class FakeSourceError(Exception):
    pass


class _RecordingSource:
    def __init__(self, result: Any = None, error: Exception | None = None) -> None:
        self.calls: list[tuple[str, tuple[Any, ...], dict[str, Any]]] = []
        self._result = result
        self._error = error

    def _record(self, method: str, *args: Any, **kwargs: Any) -> Any:
        self.calls.append((method, args, kwargs))
        if self._error is not None:
            raise self._error
        return self._result

    def validate_credentials(self, *args: Any, **kwargs: Any) -> Any:
        return self._record("validate_credentials", *args, **kwargs)

    def validate_credentials_for_access_method(self, *args: Any, **kwargs: Any) -> Any:
        return self._record("validate_credentials_for_access_method", *args, **kwargs)

    def get_schemas(self, *args: Any, **kwargs: Any) -> Any:
        return self._record("get_schemas", *args, **kwargs)

    def describe_pinned_schema(self, *args: Any, **kwargs: Any) -> Any:
        return self._record("describe_pinned_schema", *args, **kwargs)

    def get_endpoint_permissions(self, *args: Any, **kwargs: Any) -> Any:
        return self._record("get_endpoint_permissions", *args, **kwargs)

    def get_connection_metadata(self, *args: Any, **kwargs: Any) -> Any:
        return self._record("get_connection_metadata", *args, **kwargs)

    def get_oauth_accounts(self, *args: Any, **kwargs: Any) -> Any:
        return self._record("get_oauth_accounts", *args, **kwargs)

    def get_credential_accounts(self, *args: Any, **kwargs: Any) -> Any:
        return self._record("get_credential_accounts", *args, **kwargs)

    def preview_resource(self, *args: Any, **kwargs: Any) -> Any:
        return self._record("preview_resource", *args, **kwargs)

    def create_webhook(self, *args: Any, **kwargs: Any) -> Any:
        return self._record("create_webhook", *args, **kwargs)

    def sync_webhook_events(self, *args: Any, **kwargs: Any) -> Any:
        return self._record("sync_webhook_events", *args, **kwargs)

    def get_external_webhook_info(self, *args: Any, **kwargs: Any) -> Any:
        return self._record("get_external_webhook_info", *args, **kwargs)

    def delete_webhook(self, *args: Any, **kwargs: Any) -> Any:
        return self._record("delete_webhook", *args, **kwargs)

    def webhook_inputs_updated(self, *args: Any, **kwargs: Any) -> Any:
        return self._record("webhook_inputs_updated", *args, **kwargs)


class _SourceWithoutOptionalCalls:
    pass


# (case name, executor method, source method, executor args, executor kwargs, expected source args, expected source kwargs, result)
DELEGATION_CASES: list[tuple[str, str, str, tuple[Any, ...], dict[str, Any], tuple[Any, ...], dict[str, Any], Any]] = [
    (
        "validate_defaults",
        "validate",
        "validate_credentials",
        (),
        {},
        (CONFIG, TEAM_ID),
        {"schema_name": None, "api_version": None},
        (True, None),
    ),
    (
        "validate_schema_and_version",
        "validate",
        "validate_credentials",
        (),
        {"schema_name": "orders", "api_version": "2024-01-01"},
        (CONFIG, TEAM_ID),
        {"schema_name": "orders", "api_version": "2024-01-01"},
        (False, "bad key"),
    ),
    (
        "validate_custom_source_owner",
        "validate",
        "validate_credentials",
        (),
        {"source_id": "src-1", "owner_user_id": 42, "api_version": "v2"},
        (CONFIG, TEAM_ID),
        {"schema_name": None, "api_version": "v2", "source_id": "src-1", "owner_user_id": 42},
        (True, None),
    ),
    (
        "validate_ignores_require_ssl_without_access_method",
        "validate",
        "validate_credentials",
        (),
        {"require_ssl": True},
        (CONFIG, TEAM_ID),
        {"schema_name": None, "api_version": None},
        (True, None),
    ),
    (
        "validate_access_method_defaults",
        "validate",
        "validate_credentials_for_access_method",
        (),
        {"access_method": "direct"},
        (CONFIG, TEAM_ID, "direct"),
        {"schema_name": None, "api_version": None, "require_ssl": False},
        (True, None),
    ),
    (
        "validate_access_method_require_ssl",
        "validate",
        "validate_credentials_for_access_method",
        (),
        {"access_method": "warehouse", "require_ssl": True, "api_version": "v1", "schema_name": "orders"},
        (CONFIG, TEAM_ID, "warehouse"),
        {"schema_name": "orders", "api_version": "v1", "require_ssl": True},
        (False, "SSL required"),
    ),
    (
        "validate_access_method_ignores_custom_source_arguments",
        "validate",
        "validate_credentials_for_access_method",
        (),
        {"access_method": "direct", "source_id": "src-1", "owner_user_id": 42},
        (CONFIG, TEAM_ID, "direct"),
        {"schema_name": None, "api_version": None, "require_ssl": False},
        (True, None),
    ),
    (
        "discover_schemas_defaults",
        "discover_schemas",
        "get_schemas",
        (),
        {},
        (CONFIG, TEAM_ID),
        {"names": None, "force_refresh": False, "api_version": None},
        [SCHEMA],
    ),
    (
        "discover_schemas_names_refresh_and_version",
        "discover_schemas",
        "get_schemas",
        (),
        {"names": ["orders"], "force_refresh": True, "api_version": "v3"},
        (CONFIG, TEAM_ID),
        {"names": ["orders"], "force_refresh": True, "api_version": "v3"},
        [],
    ),
    (
        "describe_schema",
        "describe_schema",
        "describe_pinned_schema",
        ("orders", {"pinned": True}),
        {},
        (CONFIG, TEAM_ID, "orders", {"pinned": True}),
        {},
        SCHEMA,
    ),
    (
        "describe_schema_not_described",
        "describe_schema",
        "describe_pinned_schema",
        ("orders", {}),
        {},
        (CONFIG, TEAM_ID, "orders", {}),
        {},
        None,
    ),
    (
        "get_endpoint_permissions",
        "get_endpoint_permissions",
        "get_endpoint_permissions",
        (["orders", "refunds"],),
        {"api_version": "v1"},
        (CONFIG, TEAM_ID, ["orders", "refunds"]),
        {"api_version": "v1"},
        {"orders": None, "refunds": "missing scope"},
    ),
    (
        "get_connection_metadata_defaults",
        "get_connection_metadata",
        "get_connection_metadata",
        (),
        {},
        (CONFIG, TEAM_ID),
        {"require_ssl": False},
        {"server_version": "16.2"},
    ),
    (
        "get_connection_metadata_require_ssl",
        "get_connection_metadata",
        "get_connection_metadata",
        (),
        {"require_ssl": True},
        (CONFIG, TEAM_ID),
        {"require_ssl": True},
        {"server_version": "16.2"},
    ),
    (
        "preview_resource_defaults",
        "preview_resource",
        "preview_resource",
        ("orders",),
        {},
        (CONFIG, TEAM_ID, "orders", PREVIEW_DEFAULT_ROWS),
        {"owner_user_id": None},
        PREVIEW,
    ),
    (
        "preview_resource_rows_and_owner",
        "preview_resource",
        "preview_resource",
        ("orders", 25),
        {"owner_user_id": 42},
        (CONFIG, TEAM_ID, "orders", 25),
        {"owner_user_id": 42},
        PREVIEW,
    ),
    (
        "webhook_get_info_defaults",
        "webhook_get_info",
        "get_external_webhook_info",
        (WEBHOOK_URL,),
        {},
        (CONFIG, WEBHOOK_URL, TEAM_ID),
        {"api_version": None},
        ExternalWebhookInfo(exists=True, enabled_events=["charge.succeeded"]),
    ),
    (
        "get_webhook_info_not_supported",
        "webhook_get_info",
        "get_external_webhook_info",
        (WEBHOOK_URL,),
        {"api_version": "2024-01-01"},
        (CONFIG, WEBHOOK_URL, TEAM_ID),
        {"api_version": "2024-01-01"},
        None,
    ),
    (
        "webhook_create_defaults",
        "webhook_create",
        "create_webhook",
        (WEBHOOK_URL,),
        {},
        (CONFIG, WEBHOOK_URL, TEAM_ID),
        {"api_version": None},
        WebhookCreationResult(success=True, extra_inputs={"signing_secret": "whsec_example"}),
    ),
    (
        "create_webhook_failure_with_api_version",
        "webhook_create",
        "create_webhook",
        (WEBHOOK_URL,),
        {"api_version": "2024-01-01"},
        (CONFIG, WEBHOOK_URL, TEAM_ID),
        {"api_version": "2024-01-01"},
        WebhookCreationResult(success=False, error="missing permission"),
    ),
    (
        "webhook_sync_events_defaults",
        "webhook_sync_events",
        "sync_webhook_events",
        (WEBHOOK_URL, ["orders"]),
        {},
        (CONFIG, WEBHOOK_URL, TEAM_ID, ["orders"]),
        {"api_version": None},
        WebhookSyncResult(success=True),
    ),
    (
        "sync_webhook_events_api_version",
        "webhook_sync_events",
        "sync_webhook_events",
        (WEBHOOK_URL, []),
        {"api_version": "2024-01-01"},
        (CONFIG, WEBHOOK_URL, TEAM_ID, []),
        {"api_version": "2024-01-01"},
        WebhookSyncResult(success=False, error="rejected"),
    ),
    (
        "webhook_delete_defaults",
        "webhook_delete",
        "delete_webhook",
        (WEBHOOK_URL,),
        {},
        (CONFIG, WEBHOOK_URL, TEAM_ID),
        {"api_version": None},
        WebhookDeletionResult(success=True),
    ),
    (
        "delete_webhook_failure_with_api_version",
        "webhook_delete",
        "delete_webhook",
        (WEBHOOK_URL,),
        {"api_version": "2024-01-01"},
        (CONFIG, WEBHOOK_URL, TEAM_ID),
        {"api_version": "2024-01-01"},
        WebhookDeletionResult(success=False, error="not found"),
    ),
    (
        "webhook_inputs_updated_defaults",
        "webhook_inputs_updated",
        "webhook_inputs_updated",
        (WEBHOOK_URL, {"signing_secret": "whsec_example"}),
        {},
        (CONFIG, WEBHOOK_URL, TEAM_ID, {"signing_secret": "whsec_example"}),
        {"api_version": None},
        (True, None),
    ),
    (
        "webhook_inputs_updated_failure_with_api_version",
        "webhook_inputs_updated",
        "webhook_inputs_updated",
        (WEBHOOK_URL, {"signing_secret": "whsec_example"}),
        {"api_version": "2024-01-01"},
        (CONFIG, WEBHOOK_URL, TEAM_ID, {"signing_secret": "whsec_example"}),
        {"api_version": "2024-01-01"},
        (False, "could not enable the webhook"),
    ),
]

# (case name, list_accounts kwargs, source method, expected source args, expected source kwargs, result)
LIST_ACCOUNTS_CASES: list[tuple[str, dict[str, Any], str, tuple[Any, ...], dict[str, Any], Any]] = [
    (
        "oauth_defaults",
        {"kind": "oauth", "integration_id": 55},
        "get_oauth_accounts",
        (55, TEAM_ID),
        {"search": None},
        [ACCOUNT],
    ),
    (
        "oauth_search",
        {"kind": "oauth", "integration_id": 55, "search": "main"},
        "get_oauth_accounts",
        (55, TEAM_ID),
        {"search": "main"},
        [ACCOUNT],
    ),
    (
        "oauth_empty_result",
        {"kind": "oauth", "integration_id": 55},
        "get_oauth_accounts",
        (55, TEAM_ID),
        {"search": None},
        [],
    ),
    (
        "credential_defaults",
        {"kind": "credential", "config": CONFIG},
        "get_credential_accounts",
        (CONFIG, TEAM_ID),
        {"api_version": None},
        [ACCOUNT],
    ),
    (
        "credential_api_version",
        {"kind": "credential", "config": CONFIG, "api_version": "v2"},
        "get_credential_accounts",
        (CONFIG, TEAM_ID),
        {"api_version": "v2"},
        [],
    ),
]


class TestLocalExecutor:
    @parameterized.expand(DELEGATION_CASES)
    def test_delegates_to_registered_source(
        self,
        _name: str,
        method: str,
        source_method: str,
        args: tuple[Any, ...],
        kwargs: dict[str, Any],
        expected_args: tuple[Any, ...],
        expected_kwargs: dict[str, Any],
        result: Any,
    ) -> None:
        source = _RecordingSource(result=result)
        with patch.dict(SourceRegistry._sources, {SOURCE_TYPE: source}):
            returned = getattr(LocalExecutor(), method)(SOURCE_TYPE, CONFIG, TEAM_ID, *args, **kwargs)

        assert returned is result
        assert source.calls == [(source_method, expected_args, expected_kwargs)]

    @parameterized.expand([(case[0], case[1], case[3], case[4]) for case in DELEGATION_CASES])
    def test_source_error_propagates(
        self, _name: str, method: str, args: tuple[Any, ...], kwargs: dict[str, Any]
    ) -> None:
        error = FakeSourceError("connection refused")
        source = _RecordingSource(error=error)
        with patch.dict(SourceRegistry._sources, {SOURCE_TYPE: source}):
            with pytest.raises(FakeSourceError) as raised:
                getattr(LocalExecutor(), method)(SOURCE_TYPE, CONFIG, TEAM_ID, *args, **kwargs)

        assert raised.value is error

    @parameterized.expand(LIST_ACCOUNTS_CASES)
    def test_list_accounts_delegates_to_registered_source(
        self,
        _name: str,
        kwargs: dict[str, Any],
        source_method: str,
        expected_args: tuple[Any, ...],
        expected_kwargs: dict[str, Any],
        result: Any,
    ) -> None:
        source = _RecordingSource(result=result)
        with patch.dict(SourceRegistry._sources, {SOURCE_TYPE: source}):
            returned = LocalExecutor().list_accounts(SOURCE_TYPE, TEAM_ID, **kwargs)

        assert returned is result
        assert source.calls == [(source_method, expected_args, expected_kwargs)]

    @parameterized.expand(
        [
            ("oauth", {"kind": "oauth", "integration_id": 55}),
            ("credential", {"kind": "credential", "config": CONFIG}),
        ]
    )
    def test_list_accounts_error_propagates(self, _name: str, kwargs: dict[str, Any]) -> None:
        error = FakeSourceError("token revoked")
        source = _RecordingSource(error=error)
        with patch.dict(SourceRegistry._sources, {SOURCE_TYPE: source}):
            with pytest.raises(FakeSourceError) as raised:
                LocalExecutor().list_accounts(SOURCE_TYPE, TEAM_ID, **kwargs)

        assert raised.value is error

    @parameterized.expand(
        [
            ("oauth_without_integration_id", {"kind": "oauth"}, "needs integration_id"),
            ("oauth_with_only_config", {"kind": "oauth", "config": CONFIG}, "needs integration_id"),
            ("credential_without_config", {"kind": "credential"}, "needs config"),
            ("credential_with_only_integration_id", {"kind": "credential", "integration_id": 55}, "needs config"),
            (
                "unknown_kind",
                {"kind": "api_key", "config": CONFIG, "integration_id": 55},
                "Unknown account listing kind",
            ),
        ]
    )
    def test_list_accounts_rejects_missing_inputs_before_calling_the_source(
        self, _name: str, kwargs: dict[str, Any], message: str
    ) -> None:
        source = _RecordingSource(result=[])
        with patch.dict(SourceRegistry._sources, {SOURCE_TYPE: source}):
            with pytest.raises(ValueError, match=message):
                LocalExecutor().list_accounts(SOURCE_TYPE, TEAM_ID, **kwargs)

        assert source.calls == []

    @parameterized.expand(
        [
            ("list_accounts_oauth", {"kind": "oauth", "integration_id": 55}),
            ("list_accounts_credential", {"kind": "credential", "config": CONFIG}),
        ]
    )
    def test_list_accounts_refuses_source_without_the_call(self, _name: str, kwargs: dict[str, Any]) -> None:
        with patch.dict(SourceRegistry._sources, {SOURCE_TYPE: _SourceWithoutOptionalCalls()}):
            with pytest.raises(TypeError):
                LocalExecutor().list_accounts(SOURCE_TYPE, TEAM_ID, **kwargs)

    @parameterized.expand(
        [
            ("preview_resource", (CONFIG, TEAM_ID, "orders")),
            ("webhook_get_info", (CONFIG, TEAM_ID, WEBHOOK_URL)),
            ("webhook_create", (CONFIG, TEAM_ID, WEBHOOK_URL)),
            ("webhook_sync_events", (CONFIG, TEAM_ID, WEBHOOK_URL, [])),
            ("webhook_delete", (CONFIG, TEAM_ID, WEBHOOK_URL)),
            ("webhook_inputs_updated", (CONFIG, TEAM_ID, WEBHOOK_URL, {})),
        ]
    )
    def test_refuses_source_without_the_call(self, method: str, args: tuple[Any, ...]) -> None:
        with patch.dict(SourceRegistry._sources, {SOURCE_TYPE: _SourceWithoutOptionalCalls()}):
            with pytest.raises(TypeError):
                getattr(LocalExecutor(), method)(SOURCE_TYPE, *args)

    def test_connection_metadata_is_none_when_source_has_no_metadata_call(self) -> None:
        with patch.dict(SourceRegistry._sources, {SOURCE_TYPE: _SourceWithoutOptionalCalls()}):
            assert LocalExecutor().get_connection_metadata(SOURCE_TYPE, CONFIG, TEAM_ID) is None

    def test_access_method_check_refuses_source_without_it(self) -> None:
        with patch.dict(SourceRegistry._sources, {SOURCE_TYPE: _SourceWithoutOptionalCalls()}):
            with pytest.raises(TypeError):
                LocalExecutor().validate(SOURCE_TYPE, CONFIG, TEAM_ID, access_method="direct")


POSTGRES_CONFIG = {
    "host": "db.example.com",
    "port": 5432,
    "user": "writer",
    "password": "hunter2",
    "ssl_mode": "require",
    "ssl_root_cert": "system",
    "database": "analytics",
    "schema": "posthog",
}
MOTHERDUCK_CONFIG = {"access_token": "md-token", "database": "analytics", "schema": "synced"}
TEST_STEP = DestinationTestStep(
    name="Check credentials",
    description="Checks the credentials",
    result=DestinationTestStepResult(status="Passed", message=None),
)


class TestLocalExecutorDestinations:
    @parameterized.expand(
        [
            ("postgres_usable", "Postgres", POSTGRES_CONFIG, None),
            ("postgres_unreachable", "Postgres", POSTGRES_CONFIG, "unreachable"),
            ("motherduck_usable", "MotherDuck", MOTHERDUCK_CONFIG, None),
            ("motherduck_busy", "MotherDuck", MOTHERDUCK_CONFIG, "busy"),
        ]
    )
    def test_check_connection_runs_the_probe_for_the_destination_type(
        self, _name: str, destination_type: str, config: dict[str, Any], failure: str | None
    ) -> None:
        probe = MagicMock(return_value=failure)
        other_probe = MagicMock()
        probes = {destination_type: probe, "Other": other_probe}
        with patch.dict(destination_checks.DESTINATION_PROBES, probes, clear=True):
            returned = LocalExecutor().destination_check_connection(destination_type, config, TEAM_ID)

        assert returned == failure
        probe.assert_called_once_with(config, TEAM_ID)
        other_probe.assert_not_called()

    def test_motherduck_probe_uses_the_timeout(self) -> None:
        with patch.object(destination_checks, "probe_motherduck_destination", return_value="busy") as probe:
            returned = LocalExecutor().destination_check_connection("MotherDuck", MOTHERDUCK_CONFIG, TEAM_ID)

        assert returned == "busy"
        probe.assert_called_once_with(
            "md-token",
            "analytics",
            "synced",
            timeout_seconds=destination_checks.MOTHERDUCK_CONNECT_TIMEOUT_SECONDS,
        )

    @parameterized.expand([("postgres", "Postgres"), ("motherduck", "MotherDuck")])
    def test_check_connection_errors_propagate(self, _name: str, destination_type: str) -> None:
        error = FakeSourceError("probe crashed")
        with patch.dict(destination_checks.DESTINATION_PROBES, {destination_type: MagicMock(side_effect=error)}):
            with pytest.raises(FakeSourceError) as raised:
                LocalExecutor().destination_check_connection(destination_type, {}, TEAM_ID)

        assert raised.value is error

    @parameterized.expand([("redshift", "Redshift"), ("s3", "S3"), ("empty", "")])
    def test_check_connection_rejects_a_type_without_a_probe(self, _name: str, destination_type: str) -> None:
        with pytest.raises(destination_checks.UnsupportedDestinationTypeError):
            LocalExecutor().destination_check_connection(destination_type, {}, TEAM_ID)

    @parameterized.expand([("first_step", 0), ("later_step", 2)])
    def test_run_test_step_executes_the_resolved_config(self, _name: str, step: int) -> None:
        resolved: dict[str, Any] = {"bucket_name": "exports", "region": None, "integration": {"config": {}}}
        with patch(
            "products.warehouse_sources.backend.connector_gateway.executor.batch_exports_api.execute_destination_test_step",
            return_value=TEST_STEP,
        ) as execute_step:
            returned = LocalExecutor().destination_run_test_step("AwsS3", resolved, TEAM_ID, step=step)

        assert returned is TEST_STEP
        execute_step.assert_called_once_with(destination_type="AwsS3", config=resolved, step=step)

    def test_run_test_step_error_propagates(self) -> None:
        error = FakeSourceError("step crashed")
        with patch(
            "products.warehouse_sources.backend.connector_gateway.executor.batch_exports_api.execute_destination_test_step",
            side_effect=error,
        ):
            with pytest.raises(FakeSourceError) as raised:
                LocalExecutor().destination_run_test_step("AwsS3", {}, TEAM_ID, step=0)

        assert raised.value is error


@pytest.mark.parametrize(
    "get_executor_fn",
    [
        pytest.param(get_executor, id="executor_module"),
        pytest.param(connector_executor_facade.get_executor, id="facade"),
    ],
)
def test_get_executor_returns_local_executor(get_executor_fn: Any) -> None:
    assert isinstance(get_executor_fn(TEAM_ID), LocalExecutor)
