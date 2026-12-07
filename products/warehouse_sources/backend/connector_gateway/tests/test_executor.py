from typing import Any

import pytest
from unittest.mock import patch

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


# (case name, executor method, executor args, executor kwargs, expected source args, expected source kwargs, result)
DELEGATION_CASES: list[tuple[str, str, tuple[Any, ...], dict[str, Any], tuple[Any, ...], dict[str, Any], Any]] = [
    (
        "validate_credentials_defaults",
        "validate_credentials",
        (),
        {},
        (CONFIG, TEAM_ID),
        {"schema_name": None, "api_version": None},
        (True, None),
    ),
    (
        "validate_credentials_schema_and_version",
        "validate_credentials",
        (),
        {"schema_name": "orders", "api_version": "2024-01-01"},
        (CONFIG, TEAM_ID),
        {"schema_name": "orders", "api_version": "2024-01-01"},
        (False, "bad key"),
    ),
    (
        "validate_credentials_custom_source_owner",
        "validate_credentials",
        (),
        {"source_id": "src-1", "owner_user_id": 42, "api_version": "v2"},
        (CONFIG, TEAM_ID),
        {"schema_name": None, "api_version": "v2", "source_id": "src-1", "owner_user_id": 42},
        (True, None),
    ),
    (
        "validate_credentials_for_access_method_defaults",
        "validate_credentials_for_access_method",
        ("direct",),
        {},
        (CONFIG, TEAM_ID, "direct"),
        {"schema_name": None, "api_version": None, "require_ssl": False},
        (True, None),
    ),
    (
        "validate_credentials_for_access_method_require_ssl",
        "validate_credentials_for_access_method",
        ("warehouse",),
        {"require_ssl": True, "api_version": "v1", "schema_name": "orders"},
        (CONFIG, TEAM_ID, "warehouse"),
        {"schema_name": "orders", "api_version": "v1", "require_ssl": True},
        (False, "SSL required"),
    ),
    (
        "get_schemas_defaults",
        "get_schemas",
        (),
        {},
        (CONFIG, TEAM_ID),
        {"names": None, "force_refresh": False, "api_version": None},
        [SCHEMA],
    ),
    (
        "get_schemas_names_refresh_and_version",
        "get_schemas",
        (),
        {"names": ["orders"], "force_refresh": True, "api_version": "v3"},
        (CONFIG, TEAM_ID),
        {"names": ["orders"], "force_refresh": True, "api_version": "v3"},
        [],
    ),
    (
        "describe_pinned_schema",
        "describe_pinned_schema",
        ("orders", {"pinned": True}),
        {},
        (CONFIG, TEAM_ID, "orders", {"pinned": True}),
        {},
        SCHEMA,
    ),
    (
        "describe_pinned_schema_not_described",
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
        (["orders", "refunds"],),
        {"api_version": "v1"},
        (CONFIG, TEAM_ID, ["orders", "refunds"]),
        {"api_version": "v1"},
        {"orders": None, "refunds": "missing scope"},
    ),
    (
        "get_connection_metadata_defaults",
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
        (),
        {"require_ssl": True},
        (CONFIG, TEAM_ID),
        {"require_ssl": True},
        {"server_version": "16.2"},
    ),
    (
        "list_credential_accounts_defaults",
        "list_credential_accounts",
        (),
        {},
        (CONFIG, TEAM_ID),
        {"api_version": None},
        [ACCOUNT],
    ),
    (
        "list_credential_accounts_api_version",
        "list_credential_accounts",
        (),
        {"api_version": "v2"},
        (CONFIG, TEAM_ID),
        {"api_version": "v2"},
        [],
    ),
    (
        "preview_resource_defaults",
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
        ("orders", 25),
        {"owner_user_id": 42},
        (CONFIG, TEAM_ID, "orders", 25),
        {"owner_user_id": 42},
        PREVIEW,
    ),
    (
        "get_webhook_info_defaults",
        "get_webhook_info",
        (WEBHOOK_URL,),
        {},
        (CONFIG, WEBHOOK_URL, TEAM_ID),
        {"api_version": None},
        ExternalWebhookInfo(exists=True, enabled_events=["charge.succeeded"]),
    ),
    (
        "get_webhook_info_not_supported",
        "get_webhook_info",
        (WEBHOOK_URL,),
        {"api_version": "2024-01-01"},
        (CONFIG, WEBHOOK_URL, TEAM_ID),
        {"api_version": "2024-01-01"},
        None,
    ),
    (
        "create_webhook_defaults",
        "create_webhook",
        (WEBHOOK_URL,),
        {},
        (CONFIG, WEBHOOK_URL, TEAM_ID),
        {"api_version": None},
        WebhookCreationResult(success=True, extra_inputs={"signing_secret": "whsec_example"}),
    ),
    (
        "create_webhook_failure_with_api_version",
        "create_webhook",
        (WEBHOOK_URL,),
        {"api_version": "2024-01-01"},
        (CONFIG, WEBHOOK_URL, TEAM_ID),
        {"api_version": "2024-01-01"},
        WebhookCreationResult(success=False, error="missing permission"),
    ),
    (
        "sync_webhook_events_defaults",
        "sync_webhook_events",
        (WEBHOOK_URL, ["orders"]),
        {},
        (CONFIG, WEBHOOK_URL, TEAM_ID, ["orders"]),
        {"api_version": None},
        WebhookSyncResult(success=True),
    ),
    (
        "sync_webhook_events_api_version",
        "sync_webhook_events",
        (WEBHOOK_URL, []),
        {"api_version": "2024-01-01"},
        (CONFIG, WEBHOOK_URL, TEAM_ID, []),
        {"api_version": "2024-01-01"},
        WebhookSyncResult(success=False, error="rejected"),
    ),
    (
        "delete_webhook_defaults",
        "delete_webhook",
        (WEBHOOK_URL,),
        {},
        (CONFIG, WEBHOOK_URL, TEAM_ID),
        {"api_version": None},
        WebhookDeletionResult(success=True),
    ),
    (
        "delete_webhook_failure_with_api_version",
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
        (WEBHOOK_URL, {"signing_secret": "whsec_example"}),
        {},
        (CONFIG, WEBHOOK_URL, TEAM_ID, {"signing_secret": "whsec_example"}),
        {"api_version": None},
        (True, None),
    ),
    (
        "webhook_inputs_updated_failure_with_api_version",
        "webhook_inputs_updated",
        (WEBHOOK_URL, {"signing_secret": "whsec_example"}),
        {"api_version": "2024-01-01"},
        (CONFIG, WEBHOOK_URL, TEAM_ID, {"signing_secret": "whsec_example"}),
        {"api_version": "2024-01-01"},
        (False, "could not enable the webhook"),
    ),
]

# Executor methods whose source method has another name.
SOURCE_METHOD_NAMES = {
    "list_credential_accounts": "get_credential_accounts",
    "get_webhook_info": "get_external_webhook_info",
}

# (case name, args after the source type, kwargs, expected source args, expected source kwargs, result)
OAUTH_ACCOUNTS_CASES: list[tuple[str, tuple[Any, ...], dict[str, Any], tuple[Any, ...], dict[str, Any], Any]] = [
    ("defaults", (55,), {}, (55, TEAM_ID), {"search": None}, [ACCOUNT]),
    ("search", (55,), {"search": "main"}, (55, TEAM_ID), {"search": "main"}, [ACCOUNT]),
    ("empty_result", (55,), {}, (55, TEAM_ID), {"search": None}, []),
]


class TestLocalExecutor:
    @parameterized.expand(DELEGATION_CASES)
    def test_delegates_to_registered_source(
        self,
        _name: str,
        method: str,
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
        assert source.calls == [(SOURCE_METHOD_NAMES.get(method, method), expected_args, expected_kwargs)]

    @parameterized.expand([(case[0], case[1], case[2], case[3]) for case in DELEGATION_CASES])
    def test_source_error_propagates(
        self, _name: str, method: str, args: tuple[Any, ...], kwargs: dict[str, Any]
    ) -> None:
        error = FakeSourceError("connection refused")
        source = _RecordingSource(error=error)
        with patch.dict(SourceRegistry._sources, {SOURCE_TYPE: source}):
            with pytest.raises(FakeSourceError) as raised:
                getattr(LocalExecutor(), method)(SOURCE_TYPE, CONFIG, TEAM_ID, *args, **kwargs)

        assert raised.value is error

    @parameterized.expand(OAUTH_ACCOUNTS_CASES)
    def test_list_oauth_accounts_delegates_to_registered_source(
        self,
        _name: str,
        args: tuple[Any, ...],
        kwargs: dict[str, Any],
        expected_args: tuple[Any, ...],
        expected_kwargs: dict[str, Any],
        result: Any,
    ) -> None:
        source = _RecordingSource(result=result)
        with patch.dict(SourceRegistry._sources, {SOURCE_TYPE: source}):
            returned = LocalExecutor().list_oauth_accounts(SOURCE_TYPE, *args, TEAM_ID, **kwargs)

        assert returned is result
        assert source.calls == [("get_oauth_accounts", expected_args, expected_kwargs)]

    def test_list_oauth_accounts_error_propagates(self) -> None:
        error = FakeSourceError("token revoked")
        source = _RecordingSource(error=error)
        with patch.dict(SourceRegistry._sources, {SOURCE_TYPE: source}):
            with pytest.raises(FakeSourceError) as raised:
                LocalExecutor().list_oauth_accounts(SOURCE_TYPE, 55, TEAM_ID)

        assert raised.value is error

    @parameterized.expand(
        [
            ("list_oauth_accounts", (55, TEAM_ID)),
            ("list_credential_accounts", (CONFIG, TEAM_ID)),
            ("preview_resource", (CONFIG, TEAM_ID, "orders")),
            ("get_webhook_info", (CONFIG, TEAM_ID, WEBHOOK_URL)),
            ("create_webhook", (CONFIG, TEAM_ID, WEBHOOK_URL)),
            ("sync_webhook_events", (CONFIG, TEAM_ID, WEBHOOK_URL, [])),
            ("delete_webhook", (CONFIG, TEAM_ID, WEBHOOK_URL)),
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
                LocalExecutor().validate_credentials_for_access_method(SOURCE_TYPE, CONFIG, TEAM_ID, "direct")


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
        [("usable", None), ("unreachable", "unreachable"), ("missing_privilege", "missing_privilege")]
    )
    def test_postgres_check_returns_the_probe_result(self, _name: str, failure: str | None) -> None:
        with patch.object(destination_checks, "probe_postgres", return_value=failure) as probe:
            returned = LocalExecutor().destination_check_postgres(POSTGRES_CONFIG, TEAM_ID)

        assert returned == failure
        probe.assert_called_once_with(POSTGRES_CONFIG, TEAM_ID)

    @parameterized.expand([("usable", None), ("authentication", "authentication"), ("busy", "busy")])
    def test_motherduck_check_probes_with_the_timeout(self, _name: str, failure: str | None) -> None:
        with patch.object(destination_checks, "probe_motherduck_destination", return_value=failure) as probe:
            returned = LocalExecutor().destination_check_motherduck(MOTHERDUCK_CONFIG, TEAM_ID)

        assert returned == failure
        probe.assert_called_once_with(
            "md-token",
            "analytics",
            "synced",
            timeout_seconds=destination_checks.MOTHERDUCK_CONNECT_TIMEOUT_SECONDS,
        )

    @parameterized.expand(
        [
            ("postgres", "probe_postgres", "destination_check_postgres", (POSTGRES_CONFIG, TEAM_ID)),
            (
                "motherduck",
                "probe_motherduck_destination",
                "destination_check_motherduck",
                (MOTHERDUCK_CONFIG, TEAM_ID),
            ),
        ]
    )
    def test_check_errors_propagate(self, _name: str, probe: str, method: str, args: tuple[Any, ...]) -> None:
        error = FakeSourceError("probe crashed")
        with patch.object(destination_checks, probe, side_effect=error):
            with pytest.raises(FakeSourceError) as raised:
                getattr(LocalExecutor(), method)(*args)

        assert raised.value is error

    @parameterized.expand([("with_integration", 12), ("without_integration", None)])
    def test_run_test_step_calls_the_batch_exports_facade(self, _name: str, integration_id: int | None) -> None:
        config = {"bucket_name": "exports", "region": None}
        with patch(
            "products.warehouse_sources.backend.connector_gateway.executor.batch_exports_api.run_destination_test_step",
            return_value=TEST_STEP,
        ) as run_step:
            returned = LocalExecutor().destination_run_test_step(
                "AwsS3", config, TEAM_ID, integration_id=integration_id, step=1
            )

        assert returned is TEST_STEP
        run_step.assert_called_once_with(
            TEAM_ID, destination_type="AwsS3", config=config, integration_id=integration_id, step=1
        )

    def test_run_test_step_error_propagates(self) -> None:
        error = FakeSourceError("step crashed")
        with patch(
            "products.warehouse_sources.backend.connector_gateway.executor.batch_exports_api.run_destination_test_step",
            side_effect=error,
        ):
            with pytest.raises(FakeSourceError) as raised:
                LocalExecutor().destination_run_test_step("AwsS3", {}, TEAM_ID, integration_id=None, step=0)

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
