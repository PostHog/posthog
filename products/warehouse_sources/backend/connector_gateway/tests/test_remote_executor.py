import os
import sys
import socket
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest
from posthog.test.base import BaseTest
from unittest.mock import patch

from django.test import SimpleTestCase, override_settings

import psycopg
import requests
from parameterized import parameterized

from products.batch_exports.backend.facade.contracts import DestinationTestStep, DestinationTestStepResult
from products.warehouse_sources.backend.connector_gateway import (
    client as client_module,
    executor as executor_module,
    remote_executor as remote_executor_module,
)
from products.warehouse_sources.backend.connector_gateway.cdc_args import (
    CdcAlterTablesArgs,
    CdcCheckPrerequisitesArgs,
    CdcRecreateStreamArgs,
    CdcSetupResourcesArgs,
)
from products.warehouse_sources.backend.connector_gateway.classification import make_discovery_classifier
from products.warehouse_sources.backend.connector_gateway.contract import (
    ActionRequest,
    ActionResult,
    CdcPrerequisitesResult,
    CdcSourceFieldsResult,
    CdcStatusResult,
    ConnectorAction,
    DestinationCheckResult,
    DestinationTestOutcome,
    DestinationTestStepResult as ContractDestinationTestStepResult,
    DiscoverSchemasArgs,
    DiscoverSchemasResult,
    ExternalWebhookInfo as ContractExternalWebhookInfo,
    NoResult,
    ResolvedConfig,
    SourceError,
    SourceErrorCode,
    TeamContext,
    TokenRefreshRequired,
    TransportError,
    TransportErrorKind,
    WebhookCreateResult,
    WebhookInfoResult,
    WebhookOutcomeResult,
    build_request,
)
from products.warehouse_sources.backend.connector_gateway.executor import LocalExecutor, get_executor
from products.warehouse_sources.backend.connector_gateway.remote_executor import (
    CONNECTOR_GATEWAY_FLAG,
    CONNECTOR_GATEWAY_MUTATIONS_FLAG,
    RemoteExecutor,
    exception_for,
)
from products.warehouse_sources.backend.connector_gateway.source_models import schema_to_contract
from products.warehouse_sources.backend.facade.contracts import (
    CONNECTOR_GATEWAY_TIMEOUT_MESSAGE,
    CONNECTOR_GATEWAY_UNAVAILABLE_MESSAGE,
    ConnectorGatewayError,
    ConnectorGatewayUnavailableError,
)
from products.warehouse_sources.backend.presentation.views.external_data_source.helpers import (
    _classify_refresh_schemas_error,
    _credentials_validation_failed,
)
from products.warehouse_sources.backend.temporal.data_imports.cdc.target import CDCTarget
from products.warehouse_sources.backend.temporal.data_imports.sources.common.base import (
    ExternalWebhookInfo,
    WebhookCreationResult,
    WebhookDeletionResult,
    WebhookSyncResult,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.common.config import Config
from products.warehouse_sources.backend.temporal.data_imports.sources.common.integration_accounts import (
    IntegrationAccount,
    IntegrationAccountListingError,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.common.mixins import (
    DATABASE_HOST_NOT_ALLOWED_ERROR,
    HostNotAllowedError,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.common.registry import SourceRegistry
from products.warehouse_sources.backend.temporal.data_imports.sources.common.schema import SourceSchema
from products.warehouse_sources.backend.temporal.data_imports.sources.custom.preview_result import PreviewResult
from products.warehouse_sources.backend.temporal.data_imports.sources.postgres.source import PostgresSource
from products.warehouse_sources.backend.types import ExternalDataSourceType

sys.path.insert(0, str(Path(__file__).resolve().parents[5] / "services" / "connector-gateway"))

from worker.actions import ActionRegistry, Deadline, Handler  # noqa: E402
from worker.actions.source import SOURCE_ACTIONS, handle_source_action  # noqa: E402
from worker.dispatch import InlineDispatcher  # noqa: E402
from worker.server import _MIDDLEWARE_KEY, ConnectorGatewayServer  # noqa: E402
from worker.state import WorkerState  # noqa: E402

JWT_KEY = "connector-gateway-unit-test-signing-key"
FLAG_CHECK = "products.warehouse_sources.backend.connector_gateway.remote_executor.feature_enabled_or_false"
SOURCE_TYPE = ExternalDataSourceType.STRIPE
WEBHOOK_URL = "https://webhooks.example.com/hook"


class _ScriptedFailure(Exception):
    pass


class _NotLoadedDriverTimeout(Exception):
    pass


# A driver class that the web process never imported, so the error cannot be rebuilt as its own type.
_NotLoadedDriverTimeout.__module__ = "a_driver_the_web_process_never_imported"
_NotLoadedDriverTimeout.__qualname__ = _NotLoadedDriverTimeout.__name__ = "PoolTimeout"


@dataclass(frozen=True)
class _Config:
    host: str


class _ScriptedSource:
    """A source whose every call returns or raises what `script` says, the same in Django and in the worker."""

    source_type = SOURCE_TYPE
    oauth_pointer_paths: frozenset[tuple[str, ...]] = frozenset()
    # `resolve_config` reads the OAuth fields of the source. The scripted source has none.
    get_source_config = SimpleNamespace(fields=[])

    def in_use_oauth_pointer(self, job_inputs: Any) -> None:
        return None

    def __init__(self, script: dict[str, Any]) -> None:
        self.script = script

    def _answer(self, method: str) -> Any:
        answer = self.script[method]
        if isinstance(answer, Exception):
            raise answer
        return answer

    def parse_config(self, job_inputs: dict[str, Any]) -> _Config:
        return _Config(**job_inputs)

    def serialize_config(self, config: _Config) -> dict[str, Any]:
        return asdict(config)

    def get_non_retryable_errors(self) -> dict[str, str | None]:
        return {"branch is hibernated": "Your database branch is hibernated. Wake it up, then try again."}

    def is_unreachable_validation_error(self, message: str) -> bool:
        return False

    def validate_credentials(self, config: Any, team_id: int, **kwargs: Any) -> tuple[bool, str | None]:
        return self._answer("validate")

    def get_schemas(self, config: Any, team_id: int, **kwargs: Any) -> list[SourceSchema]:
        return self._answer("discover_schemas")

    def describe_pinned_schema(self, config: Any, team_id: int, name: str, metadata: Any) -> SourceSchema | None:
        return self._answer("describe_schema")

    def get_endpoint_permissions(self, config: Any, team_id: int, endpoints: list[str], **kwargs: Any) -> Any:
        return self._answer("get_endpoint_permissions")

    def get_connection_metadata(self, config: Any, team_id: int, require_ssl: bool = False) -> Any:
        return self._answer("get_connection_metadata")

    def get_oauth_accounts(self, integration_id: int, team_id: int, search: str | None = None) -> Any:
        return self._answer("list_accounts")

    def get_credential_accounts(self, config: Any, team_id: int, api_version: str | None = None) -> Any:
        return self._answer("list_accounts")

    def preview_resource(self, config: Any, team_id: int, name: str, max_rows: int, **kwargs: Any) -> Any:
        return self._answer("preview_resource")

    def get_external_webhook_info(self, config: Any, url: str, team_id: int, **kwargs: Any) -> Any:
        return self._answer("webhook_get_info")

    def create_webhook(self, config: Any, url: str, team_id: int, **kwargs: Any) -> Any:
        return self._answer("webhook_create")

    def sync_webhook_events(self, config: Any, url: str, team_id: int, names: list[str], **kwargs: Any) -> Any:
        return self._answer("webhook_sync_events")

    def delete_webhook(self, config: Any, url: str, team_id: int, **kwargs: Any) -> Any:
        return self._answer("webhook_delete")

    def webhook_inputs_updated(self, config: Any, url: str, team_id: int, inputs: Any, **kwargs: Any) -> Any:
        return self._answer("webhook_inputs_updated")


class _ScriptedCdcAdapter:
    def __init__(self, script: dict[str, Any]) -> None:
        self.script = script

    def _answer(self, method: str) -> Any:
        answer = self.script[method]
        if isinstance(answer, Exception):
            raise answer
        return answer

    def validate_prerequisites(self, target: CDCTarget, **kwargs: Any) -> list[str]:
        return self._answer("cdc_check_prerequisites")

    def get_status(self, target: CDCTarget) -> dict[str, Any]:
        return self._answer("cdc_get_status")

    def setup_resources(self, target: CDCTarget, setup: dict[str, Any]) -> Any:
        return self._answer("cdc_setup_resources")

    def cleanup_resources(self, target: CDCTarget) -> None:
        return self._answer("cdc_cleanup_resources")

    def recreate_stream(self, target: CDCTarget, tables: list[str]) -> dict[str, Any]:
        return self._answer("cdc_recreate_stream")

    def add_table(self, target: CDCTarget, schema: str, table: str, active: list[str]) -> None:
        return self._answer("cdc_alter_tables")


def _target(team_id: int) -> CDCTarget:
    return CDCTarget(
        source_id="source-1",
        source_type=SOURCE_TYPE,
        team_id=team_id,
        config=CONFIG,
        require_ssl=True,
        cdc_settings={"cdc_slot_name": "posthog_slot"},
        default_schema="public",
    )


def _reference_handler(request: ActionRequest, deadline: Deadline) -> ActionResult:
    """The `webhook.*`, `cdc.*` and `destination.*` calls, run with `LocalExecutor` as a worker would run them."""
    local = LocalExecutor()
    args: Any = request.args
    team_id = request.team.team_id
    source_type = request.config.source_type
    action = request.action
    if action == ConnectorAction.DESTINATION_CHECK_CONNECTION:
        failure = local.destination_check_connection(source_type, dict(request.config.job_inputs), team_id)
        return DestinationCheckResult(failure=failure)
    if action == ConnectorAction.DESTINATION_RUN_TEST_STEP:
        step = local.destination_run_test_step(args.destination_type, dict(args.config), team_id, step=args.step)
        outcome = step.result
        return ContractDestinationTestStepResult(
            name=step.name,
            description=step.description,
            result=None if outcome is None else DestinationTestOutcome(status=outcome.status, message=outcome.message),
        )
    config = SourceRegistry.get_source(source_type).parse_config(request.config.job_inputs)
    if action.value.startswith("cdc."):
        target = CDCTarget(
            source_id=args.source_id,
            source_type=source_type,
            team_id=team_id,
            config=config,
            require_ssl=args.require_ssl,
            cdc_settings=dict(getattr(args, "cdc_settings", {})),
            default_schema=getattr(args, "default_schema", "public"),
        )
        if action == ConnectorAction.CDC_CHECK_PREREQUISITES:
            errors = local.cdc_check_prerequisites(
                source_type,
                target,
                CdcCheckPrerequisitesArgs(
                    management_mode=args.management_mode,
                    tables=args.tables,
                    setup=dict(args.setup),
                    schema=args.default_schema,
                ),
            )
            return CdcPrerequisitesResult(errors=errors)
        if action == ConnectorAction.CDC_GET_STATUS:
            return CdcStatusResult(**local.cdc_get_status(source_type, target))
        if action == ConnectorAction.CDC_SETUP_RESOURCES:
            fields, error = local.cdc_setup_resources(
                source_type, target, CdcSetupResourcesArgs(setup=dict(args.setup))
            )
            return CdcSourceFieldsResult(source_fields=fields, error=error)
        if action == ConnectorAction.CDC_CLEANUP_RESOURCES:
            local.cdc_cleanup_resources(source_type, target)
            return NoResult()
        if action == ConnectorAction.CDC_RECREATE_STREAM:
            fields = local.cdc_recreate_stream(source_type, target, CdcRecreateStreamArgs(tables=args.tables))
            return CdcSourceFieldsResult(source_fields=fields)
        local.cdc_alter_tables(
            source_type,
            target,
            CdcAlterTablesArgs(
                schema=args.table_schema, table=args.table, add=args.add, active_cdc_tables=args.active_cdc_tables
            ),
        )
        return NoResult()
    if action == ConnectorAction.WEBHOOK_GET_INFO:
        info = local.webhook_get_info(source_type, config, team_id, args.webhook_url)
        return WebhookInfoResult(info=None if info is None else ContractExternalWebhookInfo(**asdict(info)))
    if action == ConnectorAction.WEBHOOK_CREATE:
        created = local.webhook_create(source_type, config, team_id, args.webhook_url)
        return WebhookCreateResult(**asdict(created))
    if action == ConnectorAction.WEBHOOK_SYNC_EVENTS:
        synced = local.webhook_sync_events(source_type, config, team_id, args.webhook_url, args.eligible_schema_names)
        return WebhookOutcomeResult(success=synced.success, error=synced.error)
    if action == ConnectorAction.WEBHOOK_DELETE:
        deleted = local.webhook_delete(source_type, config, team_id, args.webhook_url)
        return WebhookOutcomeResult(success=deleted.success, error=deleted.error)
    success, error = local.webhook_inputs_updated(source_type, config, team_id, args.webhook_url, dict(args.inputs))
    return WebhookOutcomeResult(success=success, error=error)


class _RecordingServer(ConnectorGatewayServer):
    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.headers: list[dict[str, str | None]] = []

    def do_action(self, context: Any, action: Any) -> Any:
        middleware = context.get_middleware(_MIDDLEWARE_KEY)
        self.headers.append(
            {name: middleware.header(name) for name in ("x-connector-idempotent", "x-connector-deadline-ms")}
        )
        return super().do_action(context, action)


@contextmanager
def _gateway(handlers: dict[ConnectorAction, Handler]) -> Iterator[_RecordingServer]:
    state = WorkerState(4)
    server = _RecordingServer(
        "grpc://127.0.0.1:0",
        dispatcher=InlineDispatcher(ActionRegistry(handlers.items())),
        state=state,
        jwt_keys=[JWT_KEY],
        tls=None,
    )
    state.mark_ready()
    try:
        with override_settings(
            CONNECTOR_GATEWAY_URL=f"grpc://127.0.0.1:{server.port}", CONNECTOR_GATEWAY_JWT_SECRETS=JWT_KEY
        ):
            yield server
    finally:
        server.shutdown()


def _full_gateway() -> Any:
    handlers: dict[ConnectorAction, Handler] = dict.fromkeys(SOURCE_ACTIONS, handle_source_action)
    for action in ConnectorAction:
        handlers.setdefault(action, _reference_handler)
    return _gateway(handlers)


def _unused_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def _flags(*, enabled: bool, mutations: bool) -> Callable[..., bool]:
    def check(flag: str, *args: Any, **kwargs: Any) -> bool:
        return {CONNECTOR_GATEWAY_FLAG: enabled, CONNECTOR_GATEWAY_MUTATIONS_FLAG: mutations}[flag]

    return check


def _schema(name: str) -> SourceSchema:
    return SourceSchema(
        name=name, supports_incremental=False, supports_append=False, columns=[("id", "integer", False)]
    )


CONFIG = cast(Config, _Config(host="db.example.com"))

# Each case: the executor method, the call on an executor, what the scripted source returns, and what it raises.
_CALLS: list[tuple[str, Callable[[Any, int], Any], Any]] = [
    ("validate", lambda executor, team_id: executor.validate(SOURCE_TYPE, CONFIG, team_id), (False, "Bad key")),
    (
        "discover_schemas",
        lambda executor, team_id: executor.discover_schemas(SOURCE_TYPE, CONFIG, team_id, names=["orders"]),
        [_schema("orders")],
    ),
    (
        "describe_schema",
        lambda executor, team_id: executor.describe_schema(SOURCE_TYPE, CONFIG, team_id, "orders", {"id": 1}),
        _schema("orders"),
    ),
    (
        "get_endpoint_permissions",
        lambda executor, team_id: executor.get_endpoint_permissions(SOURCE_TYPE, CONFIG, team_id, ["orders"]),
        {"orders": "missing scope"},
    ),
    (
        "get_connection_metadata",
        lambda executor, team_id: executor.get_connection_metadata(SOURCE_TYPE, CONFIG, team_id),
        {"server_version": "16.1"},
    ),
    (
        "list_accounts",
        lambda executor, team_id: executor.list_accounts(SOURCE_TYPE, team_id, kind="credential", config=CONFIG),
        [IntegrationAccount(value="acct", display_name="Main", badges=("Active",))],
    ),
    (
        "preview_resource",
        lambda executor, team_id: executor.preview_resource(SOURCE_TYPE, CONFIG, team_id, "orders"),
        PreviewResult(rows=[{"id": 1}], row_count=1, columns=[{"name": "id", "type": "integer"}], error=None),
    ),
    (
        "webhook_get_info",
        lambda executor, team_id: executor.webhook_get_info(SOURCE_TYPE, CONFIG, team_id, WEBHOOK_URL),
        ExternalWebhookInfo(exists=True, url=WEBHOOK_URL, enabled_events=["charge.succeeded"]),
    ),
    (
        "webhook_create",
        lambda executor, team_id: executor.webhook_create(SOURCE_TYPE, CONFIG, team_id, WEBHOOK_URL),
        WebhookCreationResult(success=True, extra_inputs={"signing_secret": "whsec_fake"}, pending_inputs=["key"]),
    ),
    (
        "webhook_sync_events",
        lambda executor, team_id: executor.webhook_sync_events(SOURCE_TYPE, CONFIG, team_id, WEBHOOK_URL, ["orders"]),
        WebhookSyncResult(success=False, error="Missing scope"),
    ),
    (
        "webhook_delete",
        lambda executor, team_id: executor.webhook_delete(SOURCE_TYPE, CONFIG, team_id, WEBHOOK_URL),
        WebhookDeletionResult(success=True),
    ),
    (
        "webhook_inputs_updated",
        lambda executor, team_id: executor.webhook_inputs_updated(SOURCE_TYPE, CONFIG, team_id, WEBHOOK_URL, {"a": 1}),
        (True, None),
    ),
    (
        "cdc_check_prerequisites",
        lambda executor, team_id: executor.cdc_check_prerequisites(
            SOURCE_TYPE,
            _target(team_id),
            CdcCheckPrerequisitesArgs(management_mode="posthog", tables=["orders"], setup={}, schema="public"),
        ),
        ["wal_level must be logical"],
    ),
    (
        "cdc_get_status",
        lambda executor, team_id: executor.cdc_get_status(SOURCE_TYPE, _target(team_id)),
        {
            "slot_name": "posthog_slot",
            "publication_name": "posthog_pub",
            "slot_exists": True,
            "publication_exists": False,
            "lag_bytes": 12,
            "published_tables": ["public.orders"],
        },
    ),
    (
        "cdc_setup_resources",
        lambda executor, team_id: executor.cdc_setup_resources(
            SOURCE_TYPE, _target(team_id), CdcSetupResourcesArgs(setup={"cdc_slot_name": "posthog_slot"})
        ),
        ({"cdc_slot_name": "posthog_slot"}, None),
    ),
    (
        "cdc_cleanup_resources",
        lambda executor, team_id: executor.cdc_cleanup_resources(SOURCE_TYPE, _target(team_id)),
        None,
    ),
    (
        "cdc_recreate_stream",
        lambda executor, team_id: executor.cdc_recreate_stream(
            SOURCE_TYPE, _target(team_id), CdcRecreateStreamArgs(tables=["public.orders"])
        ),
        {"cdc_slot_name": "posthog_slot_2"},
    ),
    (
        "cdc_alter_tables",
        lambda executor, team_id: executor.cdc_alter_tables(
            SOURCE_TYPE,
            _target(team_id),
            CdcAlterTablesArgs(schema="public", table="orders", add=True, active_cdc_tables=[]),
        ),
        None,
    ),
    (
        "destination_check_connection",
        lambda executor, team_id: executor.destination_check_connection(
            "Postgres", {"host": "db.example.com"}, team_id
        ),
        "authentication",
    ),
    (
        "destination_run_test_step",
        lambda executor, team_id: executor.destination_run_test_step(
            "Postgres", {"host": "db.example.com"}, team_id, step=0
        ),
        DestinationTestStep(
            name="Connect", description="Connect to the database", result=DestinationTestStepResult("Failed", "No")
        ),
    ),
]

_FAILURES: list[tuple[str, Exception]] = [
    ("classified_driver_error", psycopg.OperationalError("connection failed: branch is hibernated")),
    ("host_not_allowed", HostNotAllowedError(f"{DATABASE_HOST_NOT_ALLOWED_ERROR}: private address")),
    ("not_implemented", NotImplementedError("no schema discovery")),
    ("account_listing", IntegrationAccountListingError("Reconnect the account")),
    ("unclassified", _ScriptedFailure("boom")),
]


def _outcome(call: Callable[[], Any], *, with_text: bool) -> tuple[Any, ...]:
    try:
        return ("result", call())
    except Exception as error:
        return (
            "error",
            type(error).__name__,
            isinstance(error, NotImplementedError),
            str(error) if with_text else None,
        )


class TestRemoteExecutorParity(BaseTest):
    @contextmanager
    def _scripted(self, method: str, answer: Any) -> Iterator[None]:
        script = {method: answer}
        probe_answer = answer if method == "destination_check_connection" else None
        with (
            patch.dict(SourceRegistry._sources, {SOURCE_TYPE: _ScriptedSource(script)}),
            patch.object(executor_module, "get_cdc_adapter_for_type", return_value=_ScriptedCdcAdapter(script)),
            patch.dict(
                "products.warehouse_sources.backend.connector_gateway.destination_checks.DESTINATION_PROBES",
                {"Postgres": lambda config, team_id: _raise_or(probe_answer)},
            ),
            patch.object(
                executor_module.batch_exports_api,
                "execute_destination_test_step",
                side_effect=lambda **kwargs: _raise_or(answer),
            ),
        ):
            yield

    @parameterized.expand([(name, name, call, answer) for name, call, answer in _CALLS])
    def test_each_action_returns_the_in_process_result(
        self, _name: str, method: str, call: Callable[[Any, int], Any], answer: Any
    ) -> None:
        with self._scripted(method, answer), _full_gateway():
            in_process = call(LocalExecutor(), self.team.pk)
            through_gateway = call(RemoteExecutor(run_mutations_remotely=True), self.team.pk)

        assert through_gateway == in_process

    @parameterized.expand(
        [
            (f"{name}_{failure_name}", name, call, failure)
            for name, call, _ in _CALLS
            for failure_name, failure in _FAILURES
            if name.startswith(("discover_schemas", "list_accounts", "webhook_create", "cdc_setup", "destination_run"))
        ]
    )
    def test_each_failure_raises_the_in_process_exception_type(
        self, _name: str, method: str, call: Callable[[Any, int], Any], failure: Exception
    ) -> None:
        # Discovery classifies every failure and keeps its text. The worker withholds the text of a failure that no
        # rule classifies, so the other actions keep only the exception type.
        with_text = method == "discover_schemas"
        with self._scripted(method, failure), _full_gateway():
            in_process = _outcome(lambda: call(LocalExecutor(), self.team.pk), with_text=with_text)
            through_gateway = _outcome(
                lambda: call(RemoteExecutor(run_mutations_remotely=True), self.team.pk), with_text=with_text
            )

        assert in_process[0] == "error"
        assert through_gateway == in_process

    @parameterized.expand(
        [
            ("refresh_fixes_it", 1, ["accounts"]),
            ("still_needs_a_refresh", 2, None),
        ]
    )
    def test_token_refresh_refreshes_once_and_sends_the_call_once_more(
        self, _name: str, refusals: int, expected_tables: list[str] | None
    ) -> None:
        seen: list[ActionRequest] = []

        def discover(request: ActionRequest, deadline: Any) -> ActionResult:
            seen.append(request)
            if len(seen) <= refusals:
                raise TokenRefreshRequired(42)
            return DiscoverSchemasResult(schemas=[schema_to_contract(_schema("accounts"))])

        with (
            patch.dict(SourceRegistry._sources, {SOURCE_TYPE: _ScriptedSource({})}),
            _gateway({ConnectorAction.SOURCE_DISCOVER_SCHEMAS: discover}),
            patch.object(
                remote_executor_module, "refresh_integrations", side_effect=lambda team_id, config, **_: config
            ) as refresh_integrations,
        ):
            executor = RemoteExecutor(run_mutations_remotely=False)
            if expected_tables is None:
                with pytest.raises(ConnectorGatewayError, match="still needs an access token refresh"):
                    executor.discover_schemas(SOURCE_TYPE, CONFIG, self.team.pk)
            else:
                schemas = executor.discover_schemas(SOURCE_TYPE, CONFIG, self.team.pk)
                assert [schema.name for schema in schemas] == expected_tables

        assert len(seen) == 2
        assert seen[0].request_id != seen[1].request_id
        refresh_integrations.assert_called_once()
        assert refresh_integrations.call_args.kwargs["integration_ids"] == [42]

    def test_with_the_flag_on_an_unreachable_gateway_is_an_error_and_never_runs_in_process(self) -> None:
        with (
            patch.dict(
                SourceRegistry._sources, {SOURCE_TYPE: _ScriptedSource({"discover_schemas": [_schema("local")]})}
            ),
            override_settings(
                CONNECTOR_GATEWAY_URL=f"grpc://127.0.0.1:{_unused_port()}", CONNECTOR_GATEWAY_JWT_SECRETS=JWT_KEY
            ),
            patch(FLAG_CHECK, return_value=True),
            pytest.raises(ConnectorGatewayUnavailableError) as raised,
        ):
            get_executor(self.team.pk).discover_schemas(SOURCE_TYPE, CONFIG, self.team.pk)

        assert raised.value.message == CONNECTOR_GATEWAY_UNAVAILABLE_MESSAGE

    @parameterized.expand(
        [
            ("mutation_with_mutations_flag", "webhook_create", True, "gateway", "false"),
            ("mutation_without_mutations_flag", "webhook_create", False, "in process", None),
            ("read_without_mutations_flag", "webhook_get_info", False, "gateway", "true"),
        ]
    )
    def test_a_non_idempotent_call_needs_the_mutations_flag_to_reach_the_gateway(
        self, _name: str, method: str, mutations: bool, ran_in: str, idempotent_header: str | None
    ) -> None:
        handlers: dict[ConnectorAction, Handler] = {
            ConnectorAction.WEBHOOK_CREATE: lambda request, deadline: WebhookCreateResult(
                success=True, error="gateway"
            ),
            ConnectorAction.WEBHOOK_GET_INFO: lambda request, deadline: WebhookInfoResult(
                info=ContractExternalWebhookInfo(exists=True, error="gateway")
            ),
        }
        script = {
            "webhook_create": WebhookCreationResult(success=True, error="in process"),
            "webhook_get_info": ExternalWebhookInfo(exists=True, error="in process"),
        }

        with (
            patch.dict(SourceRegistry._sources, {SOURCE_TYPE: _ScriptedSource(script)}),
            _gateway(handlers) as server,
            patch(FLAG_CHECK, side_effect=_flags(enabled=True, mutations=mutations)),
        ):
            result = getattr(get_executor(self.team.pk), method)(SOURCE_TYPE, CONFIG, self.team.pk, WEBHOOK_URL)

        assert result.error == ran_in
        assert [headers["x-connector-idempotent"] for headers in server.headers] == (
            [] if idempotent_header is None else [idempotent_header]
        )

    def test_the_deadline_header_is_the_action_default_timeout(self) -> None:
        with (
            patch.dict(SourceRegistry._sources, {SOURCE_TYPE: _ScriptedSource({"discover_schemas": []})}),
            _gateway({ConnectorAction.SOURCE_DISCOVER_SCHEMAS: handle_source_action}) as server,
        ):
            RemoteExecutor(run_mutations_remotely=False).discover_schemas(SOURCE_TYPE, CONFIG, self.team.pk)

        assert server.headers == [{"x-connector-idempotent": "true", "x-connector-deadline-ms": "90000"}]

    @parameterized.expand(
        [
            (
                "github_repository_picker",
                "list_accounts",
                lambda executor, team_id: executor.list_accounts(
                    ExternalDataSourceType.GITHUB, team_id, kind="oauth", integration_id=1
                ),
            ),
            (
                "aws_iam_role",
                "discover_schemas",
                lambda executor, team_id: executor.discover_schemas(
                    ExternalDataSourceType.AMAZONCLOUDWATCH,
                    SimpleNamespace(aws_auth=SimpleNamespace(selection="role", aws_integration_id=5)),
                    team_id,
                ),
            ),
            (
                "pardot_validate",
                "validate",
                lambda executor, team_id: executor.validate(ExternalDataSourceType.PARDOT, SimpleNamespace(), team_id),
            ),
            (
                "custom_inline_client_secret",
                "validate",
                lambda executor, team_id: executor.validate(
                    ExternalDataSourceType.CUSTOM, SimpleNamespace(auth_oauth2_client_secret="cs_fake"), team_id
                ),
            ),
            (
                "custom_inline_refresh_token",
                "preview_resource",
                lambda executor, team_id: executor.preview_resource(
                    ExternalDataSourceType.CUSTOM,
                    SimpleNamespace(auth_oauth2_refresh_token="rt_fake"),
                    team_id,
                    "orders",
                ),
            ),
            (
                "custom_oauth2_integration",
                "discover_schemas",
                lambda executor, team_id: executor.discover_schemas(
                    ExternalDataSourceType.CUSTOM, SimpleNamespace(auth_oauth2_integration_id="row-1"), team_id
                ),
            ),
        ]
    )
    def test_a_call_the_worker_cannot_serve_runs_in_process_and_never_reaches_the_gateway(
        self, _name: str, method: str, call: Callable[[Any, int], Any]
    ) -> None:
        in_process = object()
        handlers: dict[ConnectorAction, Handler] = dict.fromkeys(ConnectorAction, _reference_handler)

        with _gateway(handlers) as server, patch.object(LocalExecutor, method, return_value=in_process):
            result = call(RemoteExecutor(run_mutations_remotely=True), self.team.pk)

        assert result is in_process
        assert server.headers == []

    @parameterized.expand(
        [
            ("iam_role", {"selection": "role", "aws_integration_id": 5}, None),
            (
                "access_keys",
                {"selection": "access_keys", "aws_access_key_id": "AKIAFAKE", "aws_secret_access_key": "fake"},
                ConnectorGatewayUnavailableError,
            ),
        ]
    )
    def test_an_aws_iam_role_config_runs_in_process_because_the_worker_cannot_call_sts(
        self, _name: str, aws_auth: dict[str, Any], expected_error: type[Exception] | None
    ) -> None:
        source = SourceRegistry.get_source(ExternalDataSourceType.AMAZONCLOUDWATCH)
        config = source.parse_config({"aws_auth": aws_auth, "aws_region": "us-east-1"})

        with (
            override_settings(
                CONNECTOR_GATEWAY_URL=f"grpc://127.0.0.1:{_unused_port()}", CONNECTOR_GATEWAY_JWT_SECRETS=JWT_KEY
            ),
            patch.object(type(source), "get_schemas", return_value=[_schema("in_process")]),
        ):
            executor = RemoteExecutor(run_mutations_remotely=False)
            if expected_error is None:
                schemas = executor.discover_schemas(ExternalDataSourceType.AMAZONCLOUDWATCH, config, self.team.pk)
                assert [schema.name for schema in schemas] == ["in_process"]
            else:
                with pytest.raises(expected_error):
                    executor.discover_schemas(ExternalDataSourceType.AMAZONCLOUDWATCH, config, self.team.pk)


def _raise_or(answer: Any) -> Any:
    if isinstance(answer, Exception):
        raise answer
    return answer


class TestExecutorChoice(SimpleTestCase):
    @parameterized.expand(
        [
            ("no_url_no_keys", "", "", True, LocalExecutor, False),
            ("url_without_keys", "grpc://router:8815", "", True, LocalExecutor, True),
            ("keys_without_url", "", JWT_KEY, True, LocalExecutor, True),
            ("tls_url", "grpc+tls://router:8815", JWT_KEY, True, LocalExecutor, True),
            ("flag_off", "grpc://router:8815", JWT_KEY, False, LocalExecutor, False),
            (
                "flag_check_raises",
                "grpc://router:8815",
                JWT_KEY,
                RuntimeError("flag service down"),
                LocalExecutor,
                False,
            ),
            ("configured_and_flag_on", "grpc://router:8815", JWT_KEY, True, RemoteExecutor, False),
        ]
    )
    def test_the_gateway_runs_calls_only_when_configured_and_flagged(
        self, _name: str, url: str, keys: str, flag: bool | Exception, expected: type, warns: bool
    ) -> None:
        flag_check = {"side_effect": flag} if isinstance(flag, Exception) else {"return_value": flag}
        remote_executor_module._warn_misconfigured.cache_clear()

        with (
            override_settings(CONNECTOR_GATEWAY_URL=url, CONNECTOR_GATEWAY_JWT_SECRETS=keys),
            patch(FLAG_CHECK, **flag_check),
            patch.object(remote_executor_module.logger, "warning") as warning,
        ):
            executor = get_executor(7, "org-1")

        assert type(executor) is expected
        misconfigured = [
            call
            for call in warning.call_args_list
            if call.args[:1] == ("connector_gateway_misconfigured_running_locally",)
        ]
        assert bool(misconfigured) is warns


def _source_error(original: Exception) -> SourceError:
    classified = make_discovery_classifier(str(SOURCE_TYPE))(original, PostgresSource())
    assert classified is not None
    return classified


class TestErrorParity(SimpleTestCase):
    @parameterized.expand(
        [
            ("driver_auth_failure", psycopg.OperationalError('FATAL:  password authentication failed for user "app"')),
            ("http_timeout", requests.exceptions.ConnectTimeout("HTTPSConnectionPool: connect timeout")),
            ("host_not_allowed", HostNotAllowedError(f"{DATABASE_HOST_NOT_ALLOWED_ERROR}: private address")),
            ("source_specific", psycopg.OperationalError("connection failed: branch is hibernated")),
            ("not_implemented", NotImplementedError("no schema discovery")),
            ("key_error_with_quoted_text", KeyError("tables")),
            ("class_never_imported_here", _NotLoadedDriverTimeout("waited 30 seconds for a connection")),
            ("unsupported_character", UnicodeEncodeError("latin-1", "pass’word", 4, 5, "ordinal not in range(256)")),
        ]
    )
    def test_the_view_classifiers_read_a_remote_failure_as_they_read_the_local_one(
        self, _name: str, original: Exception
    ) -> None:
        source = PostgresSource()
        rebuilt = exception_for(_source_error(original))

        assert _classify_refresh_schemas_error(source, rebuilt) == _classify_refresh_schemas_error(source, original)
        assert _credentials_validation_failed(source, 7, rebuilt) == _credentials_validation_failed(source, 7, original)
        assert isinstance(rebuilt, NotImplementedError) == isinstance(original, NotImplementedError)
        assert isinstance(rebuilt, HostNotAllowedError) == isinstance(original, HostNotAllowedError)

    @parameterized.expand(
        [
            ("source_unavailable", SourceErrorCode.SOURCE_UNAVAILABLE, NotImplementedError),
            ("host_not_allowed", SourceErrorCode.HOST_NOT_ALLOWED, HostNotAllowedError),
            ("account_listing_failed", SourceErrorCode.ACCOUNT_LISTING_FAILED, IntegrationAccountListingError),
        ]
    )
    def test_a_code_the_views_handle_by_type_keeps_its_type_without_the_worker_class(
        self, _name: str, code: SourceErrorCode, expected: type[Exception]
    ) -> None:
        error = SourceError(
            code=code,
            user_message="Shown to the user",
            retryable=False,
            http_status=400,
            exception_type="a_driver_the_web_process_never_imported.DriverError",
            detail="DriverError: detail",
        )

        assert isinstance(exception_for(error), expected)

    @parameterized.expand(
        [
            ("timeout", TransportErrorKind.TIMEOUT, CONNECTOR_GATEWAY_TIMEOUT_MESSAGE),
            ("busy", TransportErrorKind.BUSY, CONNECTOR_GATEWAY_UNAVAILABLE_MESSAGE),
            ("draining", TransportErrorKind.DRAINING, CONNECTOR_GATEWAY_UNAVAILABLE_MESSAGE),
            ("child_crashed", TransportErrorKind.CHILD_CRASHED, CONNECTOR_GATEWAY_UNAVAILABLE_MESSAGE),
            ("resource_limit", TransportErrorKind.RESOURCE_LIMIT, CONNECTOR_GATEWAY_UNAVAILABLE_MESSAGE),
            ("unauthenticated", TransportErrorKind.UNAUTHENTICATED, CONNECTOR_GATEWAY_UNAVAILABLE_MESSAGE),
        ]
    )
    def test_a_call_the_gateway_did_not_finish_shows_the_user_a_gateway_message(
        self, _name: str, kind: TransportErrorKind, message: str
    ) -> None:
        error = exception_for(TransportError(kind=kind, message="worker detail", retry_safe=False))

        assert isinstance(error, ConnectorGatewayUnavailableError)
        assert _classify_refresh_schemas_error(PostgresSource(), error) == (message, False)
        assert _credentials_validation_failed(PostgresSource(), 7, error) == (False, message)


class TestClient(SimpleTestCase):
    @override_settings(CONNECTOR_GATEWAY_URL="grpc://127.0.0.1:1")
    def test_a_forked_process_makes_its_own_client(self) -> None:
        parent = client_module.get_client()

        with patch.object(client_module.os, "getpid", return_value=-1):
            child = client_module.get_client()

        assert client_module.get_client() is not child
        assert child is not parent

    @override_settings(CONNECTOR_GATEWAY_URL="grpc://router:8815")
    def test_the_channel_is_plaintext_and_ignores_the_proxy(self) -> None:
        with patch.object(client_module.flight, "FlightClient") as flight_client:
            client_module.get_client()

        assert "tls_root_certs" not in flight_client.call_args.kwargs
        assert ("grpc.enable_http_proxy", 0) in flight_client.call_args.kwargs["generic_options"]

    def test_the_router_call_ignores_the_egress_proxy_variables(self) -> None:
        handler: Handler = lambda request, deadline: DiscoverSchemasResult(schemas=[])
        proxy_variables = {name: "" for name in os.environ if "proxy" in name.lower()}
        dead_proxy = f"http://127.0.0.1:{_unused_port()}"

        with (
            _gateway({ConnectorAction.SOURCE_DISCOVER_SCHEMAS: handler}),
            patch.dict(
                os.environ,
                {**proxy_variables, "grpc_proxy": dead_proxy, "https_proxy": dead_proxy, "http_proxy": dead_proxy},
            ),
        ):
            response = client_module.get_client().call(_discover_request())

        assert response.error is None


def _discover_request() -> ActionRequest:
    return build_request(
        action=ConnectorAction.SOURCE_DISCOVER_SCHEMAS,
        args=DiscoverSchemasArgs(),
        request_id="proxy-check",
        team=TeamContext(team_id=7, organization_id="org-1", region="us"),
        config=ResolvedConfig(source_type=str(SOURCE_TYPE), job_inputs={}),
    )
