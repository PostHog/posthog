import os
import sys
import socket
import tempfile
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest
from posthog.test.base import BaseTest
from unittest.mock import patch

from django.test import SimpleTestCase, override_settings

import psycopg
import requests
from parameterized import parameterized
from prometheus_client import REGISTRY

from products.warehouse_sources.backend.connector_gateway import (
    client as client_module,
    remote_executor as remote_executor_module,
)
from products.warehouse_sources.backend.connector_gateway.codecs import encode_schemas
from products.warehouse_sources.backend.connector_gateway.contract import (
    ACTIONS,
    HEADER_IDEMPOTENT,
    ActionRequest,
    ConnectorAction,
    GatewayError,
    GatewayErrorKind,
    IntegrationSnapshot,
    ResolvedConfig,
    TeamContext,
)
from products.warehouse_sources.backend.connector_gateway.executor import LocalExecutor, get_executor
from products.warehouse_sources.backend.connector_gateway.remote_executor import (
    CONNECTOR_GATEWAY_FLAG,
    CONNECTOR_GATEWAY_MUTATIONS_FLAG,
    RemoteExecutor,
    exception_for,
)
from products.warehouse_sources.backend.connector_gateway.source_calls import classify_error
from products.warehouse_sources.backend.connector_gateway.webhook_cdc_destination_codecs import (
    encode_webhook_creation,
    encode_webhook_info,
)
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
from products.warehouse_sources.backend.temporal.data_imports.sources.common.base import (
    ExternalWebhookInfo,
    WebhookCreationResult,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.common.mixins import (
    DATABASE_HOST_NOT_ALLOWED_ERROR,
    HostNotAllowedError,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.common.registry import SourceRegistry
from products.warehouse_sources.backend.temporal.data_imports.sources.common.schema import SourceSchema
from products.warehouse_sources.backend.temporal.data_imports.sources.postgres.source import PostgresSource
from products.warehouse_sources.backend.types import ExternalDataSourceType

sys.path.insert(0, str(Path(__file__).resolve().parents[5] / "services" / "connector-gateway"))

from worker.actions import ActionFailed, ActionRegistry, Handler  # noqa: E402
from worker.dispatch import InlineDispatcher  # noqa: E402
from worker.server import _MIDDLEWARE_KEY, ConnectorGatewayServer  # noqa: E402
from worker.state import WorkerState  # noqa: E402

JWT_KEY = "connector-gateway-unit-test-signing-key"
# Only the bytes reach the client in these tests, so the PEM need not hold a real certificate.
_CA_PEM = b"-----BEGIN CERTIFICATE-----\nnot-a-real-certificate\n-----END CERTIFICATE-----\n"
FLAG_CHECK = "products.warehouse_sources.backend.connector_gateway.remote_executor.feature_enabled_or_false"
POSTGRES_INPUTS = {"host": "localhost", "port": 5432, "database": "app", "user": "app", "password": "pw"}
STRIPE_INPUTS = {"auth_method": {"selection": "api_key", "stripe_secret_key": "sk_test_fake"}}


class _NotLoadedDriverTimeout(Exception):
    pass


# A driver class that the web process never imported, so the error cannot be rebuilt as its own type.
_NotLoadedDriverTimeout.__module__ = "a_driver_the_web_process_never_imported"
_NotLoadedDriverTimeout.__qualname__ = _NotLoadedDriverTimeout.__name__ = "PoolTimeout"


class _RecordingServer(ConnectorGatewayServer):
    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.idempotent_headers: list[str | None] = []

    def do_action(self, context: Any, action: Any) -> Any:
        self.idempotent_headers.append(context.get_middleware(_MIDDLEWARE_KEY).header(HEADER_IDEMPOTENT))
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


def _unused_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def _flags(*, enabled: bool, mutations: bool) -> Callable[..., bool]:
    def check(flag: str, *args: Any, **kwargs: Any) -> bool:
        return {CONNECTOR_GATEWAY_FLAG: enabled, CONNECTOR_GATEWAY_MUTATIONS_FLAG: mutations}[flag]

    return check


def _get_schemas_request() -> ActionRequest:
    return ActionRequest(
        request_id="proxy-check",
        action=ConnectorAction.SOURCE_GET_SCHEMAS,
        team=TeamContext(team_id=7, organization_id="org-1", region="us", managed_warehouse_target=None),
        config=ResolvedConfig(source_type="Postgres", job_inputs={}, integrations=[], api_version=None),
        args={},
        deadline_seconds=ACTIONS[ConnectorAction.SOURCE_GET_SCHEMAS].timeout_seconds,
    )


def _postgres_config() -> Any:
    return PostgresSource().parse_config(POSTGRES_INPUTS)


def _schemas(*names: str) -> list[SourceSchema]:
    return [SourceSchema(name=name, supports_incremental=False, supports_append=False) for name in names]


class TestExecutorChoice(SimpleTestCase):
    @parameterized.expand(
        [
            ("no_url_no_keys", "", "", "", True, LocalExecutor, False),
            ("url_without_keys", "grpc://router:8815", "", "", True, LocalExecutor, True),
            ("keys_without_url", "", JWT_KEY, "", True, LocalExecutor, True),
            ("ca_with_plaintext_url", "grpc://router:8815", JWT_KEY, "/etc/ca.crt", True, LocalExecutor, True),
            ("flag_off", "grpc://router:8815", JWT_KEY, "", False, LocalExecutor, False),
            (
                "flag_check_raises",
                "grpc://router:8815",
                JWT_KEY,
                "",
                RuntimeError("flag service down"),
                LocalExecutor,
                False,
            ),
            ("plaintext", "grpc://router:8815", JWT_KEY, "", True, RemoteExecutor, False),
            ("tls_with_ca", "grpc+tls://router:8815", JWT_KEY, "/etc/ca.crt", True, RemoteExecutor, False),
            ("tls_with_system_roots", "grpc+tls://router:8815", JWT_KEY, "", True, RemoteExecutor, False),
        ]
    )
    def test_the_gateway_runs_calls_only_when_configured_and_flagged(
        self, _name: str, url: str, keys: str, ca_file: str, flag: bool | Exception, expected: type, warns: bool
    ) -> None:
        flag_check = {"side_effect": flag} if isinstance(flag, Exception) else {"return_value": flag}
        remote_executor_module._warn_half_configured.cache_clear()

        with (
            override_settings(
                CONNECTOR_GATEWAY_URL=url, CONNECTOR_GATEWAY_JWT_SECRETS=keys, CONNECTOR_GATEWAY_TLS_CA_FILE=ca_file
            ),
            patch(FLAG_CHECK, **flag_check),
            patch.object(remote_executor_module.logger, "warning") as warning,
        ):
            executor = get_executor(7, "org-1")

        assert type(executor) is expected
        half_configured = [
            call
            for call in warning.call_args_list
            if call.args[:1] == ("connector_gateway_half_configured_running_locally",)
        ]
        assert bool(half_configured) is warns


class TestErrorParity(SimpleTestCase):
    @parameterized.expand(
        [
            (
                "driver_auth_failure",
                psycopg.OperationalError('FATAL:  password authentication failed for user "app"'),
            ),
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
        failed = classify_error(original, source)
        rebuilt = exception_for(
            GatewayError(
                kind=failed.kind,
                exception_type=failed.exception_type,
                message=failed.message,
                expected=failed.expected,
                captured=False,
                enum_code=None,
                retry_safe=False,
            )
        )

        assert _classify_refresh_schemas_error(source, rebuilt) == _classify_refresh_schemas_error(source, original)
        assert _credentials_validation_failed(source, 7, rebuilt) == _credentials_validation_failed(source, 7, original)
        assert isinstance(rebuilt, NotImplementedError) == isinstance(original, NotImplementedError)
        assert isinstance(rebuilt, HostNotAllowedError) == isinstance(original, HostNotAllowedError)

    @parameterized.expand(
        [
            ("timeout", GatewayErrorKind.TIMEOUT, CONNECTOR_GATEWAY_TIMEOUT_MESSAGE),
            ("busy", GatewayErrorKind.BUSY, CONNECTOR_GATEWAY_UNAVAILABLE_MESSAGE),
            ("draining", GatewayErrorKind.DRAINING, CONNECTOR_GATEWAY_UNAVAILABLE_MESSAGE),
            ("child_crashed", GatewayErrorKind.CHILD_CRASHED, CONNECTOR_GATEWAY_UNAVAILABLE_MESSAGE),
            ("resource_limit", GatewayErrorKind.RESOURCE_LIMIT, CONNECTOR_GATEWAY_UNAVAILABLE_MESSAGE),
            ("unauthenticated", GatewayErrorKind.UNAUTHENTICATED, CONNECTOR_GATEWAY_UNAVAILABLE_MESSAGE),
        ]
    )
    def test_a_call_the_gateway_did_not_finish_shows_the_user_a_gateway_message(
        self, _name: str, kind: GatewayErrorKind, message: str
    ) -> None:
        error = exception_for(
            GatewayError(
                kind=kind,
                exception_type="builtins.ValueError",
                message="worker detail",
                expected=False,
                captured=False,
                enum_code=None,
                retry_safe=False,
            )
        )

        assert isinstance(error, ConnectorGatewayUnavailableError)
        assert _classify_refresh_schemas_error(PostgresSource(), error) == (message, False)
        assert _credentials_validation_failed(PostgresSource(), 7, error) == (False, message)


class TestClientCache(SimpleTestCase):
    @override_settings(CONNECTOR_GATEWAY_URL="grpc://127.0.0.1:1")
    def test_a_forked_process_makes_its_own_client(self) -> None:
        parent = client_module.get_client()

        with patch.object(client_module.os, "getpid", return_value=-1):
            child = client_module.get_client()

        assert client_module.get_client() is not child
        assert child is not parent

    @parameterized.expand(
        [
            ("plaintext", "grpc://router:8815", False, None, 0),
            ("tls_with_ca", "grpc+tls://router:8815", True, _CA_PEM, 1),
            ("tls_with_system_roots", "grpc+tls://router:8815", False, None, 1),
        ]
    )
    def test_the_url_scheme_picks_the_channel_and_the_proxy_is_always_off(
        self, _name: str, url: str, with_ca: bool, root_certs: bytes | None, tls_gauge: int
    ) -> None:
        with tempfile.TemporaryDirectory() as directory:
            ca_file = Path(directory) / "ca.crt"
            ca_file.write_bytes(_CA_PEM)
            with (
                override_settings(
                    CONNECTOR_GATEWAY_URL=url, CONNECTOR_GATEWAY_TLS_CA_FILE=str(ca_file) if with_ca else ""
                ),
                patch.object(client_module.flight, "FlightClient") as flight_client,
            ):
                client_module.get_client()

        assert flight_client.call_args.kwargs.get("tls_root_certs") == root_certs
        assert ("grpc.enable_http_proxy", 0) in flight_client.call_args.kwargs["generic_options"]
        assert REGISTRY.get_sample_value("posthog_connector_gateway_client_tls") == tls_gauge

    def test_an_unreadable_ca_fails_the_call_and_never_trusts_the_system_roots(self) -> None:
        with (
            override_settings(
                CONNECTOR_GATEWAY_URL="grpc+tls://router:8815", CONNECTOR_GATEWAY_TLS_CA_FILE="/nonexistent/ca.crt"
            ),
            patch.object(client_module.flight, "FlightClient") as flight_client,
            pytest.raises(ConnectorGatewayUnavailableError),
        ):
            client_module.get_client()

        flight_client.assert_not_called()

    def test_a_changed_ca_path_makes_a_new_client(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            first, second = Path(directory) / "first.crt", Path(directory) / "second.crt"
            first.write_bytes(_CA_PEM)
            second.write_bytes(_CA_PEM)
            with override_settings(
                CONNECTOR_GATEWAY_URL="grpc+tls://router:8815", CONNECTOR_GATEWAY_TLS_CA_FILE=str(first)
            ):
                before = client_module.get_client()
            with override_settings(
                CONNECTOR_GATEWAY_URL="grpc+tls://router:8815", CONNECTOR_GATEWAY_TLS_CA_FILE=str(second)
            ):
                after = client_module.get_client()

        assert after is not before


class TestClientProxy(SimpleTestCase):
    def test_the_router_call_ignores_the_egress_proxy_variables(self) -> None:
        handler: Handler = lambda request, deadline: encode_schemas(_schemas("direct"))
        proxy_variables = {name: "" for name in os.environ if "proxy" in name.lower()}
        dead_proxy = f"http://127.0.0.1:{_unused_port()}"

        with (
            _gateway({ConnectorAction.SOURCE_GET_SCHEMAS: handler}),
            patch.dict(
                os.environ,
                {**proxy_variables, "grpc_proxy": dead_proxy, "https_proxy": dead_proxy, "http_proxy": dead_proxy},
            ),
        ):
            response = client_module.get_client().call(_get_schemas_request())

        assert response.error is None
        assert response.result == encode_schemas(_schemas("direct"))


class TestRemoteExecutor(BaseTest):
    @parameterized.expand(
        [
            ("refresh_fixes_it", 1, ["accounts"]),
            ("still_needs_a_refresh", 2, None),
        ]
    )
    def test_token_refresh_required_refreshes_once_and_sends_the_call_once_more(
        self, _name: str, refusals: int, expected_tables: list[str] | None
    ) -> None:
        seen: list[ActionRequest] = []

        def get_schemas(request: ActionRequest, deadline: Any) -> Any:
            seen.append(request)
            if len(seen) <= refusals:
                raise ActionFailed(
                    "Integration 42 needs an access token refresh", kind=GatewayErrorKind.TOKEN_REFRESH_REQUIRED
                )
            return encode_schemas(_schemas("accounts"))

        refreshed = IntegrationSnapshot(
            id=42,
            reference="ref",
            kind="hubspot",
            integration_id=None,
            auth_type="oauth",
            config={},
            sensitive_config={"access_token": "new-token"},
            errors="",
        )

        def refresh(team_id: int, config: ResolvedConfig, *, integration_ids: Any) -> ResolvedConfig:
            return ResolvedConfig(
                source_type=config.source_type,
                job_inputs=config.job_inputs,
                integrations=[refreshed],
                api_version=config.api_version,
            )

        with (
            _gateway({ConnectorAction.SOURCE_GET_SCHEMAS: get_schemas}),
            patch(
                "products.warehouse_sources.backend.connector_gateway.remote_executor.refresh_integrations",
                side_effect=refresh,
            ) as refresh_integrations,
        ):
            executor = RemoteExecutor(run_mutations_remotely=False)
            if expected_tables is None:
                with pytest.raises(ConnectorGatewayError, match="needs an access token refresh"):
                    executor.get_schemas(ExternalDataSourceType.POSTGRES, _postgres_config(), self.team.pk)
            else:
                schemas = executor.get_schemas(ExternalDataSourceType.POSTGRES, _postgres_config(), self.team.pk)
                assert [schema.name for schema in schemas] == expected_tables

        assert len(seen) == 2
        assert seen[0].request_id != seen[1].request_id
        assert seen[1].config.integrations == [refreshed]
        refresh_integrations.assert_called_once()
        assert refresh_integrations.call_args.kwargs["integration_ids"] == [42]

    @parameterized.expand(
        [
            ("unreachable", None, CONNECTOR_GATEWAY_UNAVAILABLE_MESSAGE),
            ("busy", GatewayErrorKind.BUSY, CONNECTOR_GATEWAY_UNAVAILABLE_MESSAGE),
            ("draining", GatewayErrorKind.DRAINING, CONNECTOR_GATEWAY_UNAVAILABLE_MESSAGE),
            ("child_crashed", GatewayErrorKind.CHILD_CRASHED, CONNECTOR_GATEWAY_UNAVAILABLE_MESSAGE),
            ("timeout", GatewayErrorKind.TIMEOUT, CONNECTOR_GATEWAY_TIMEOUT_MESSAGE),
        ]
    )
    def test_with_the_flag_on_a_gateway_failure_is_an_error_and_never_runs_in_process(
        self, _name: str, kind: GatewayErrorKind | None, message: str
    ) -> None:
        def get_schemas(request: ActionRequest, deadline: Any) -> Any:
            assert kind is not None
            raise ActionFailed("worker detail", kind=kind)

        with (
            _gateway({ConnectorAction.SOURCE_GET_SCHEMAS: get_schemas}),
            patch(FLAG_CHECK, return_value=True),
            patch.object(PostgresSource, "get_schemas", side_effect=AssertionError("ran in process")),
        ):
            unreachable = {} if kind is not None else {"CONNECTOR_GATEWAY_URL": f"grpc://127.0.0.1:{_unused_port()}"}
            with override_settings(**unreachable), pytest.raises(ConnectorGatewayUnavailableError) as raised:
                get_executor(self.team.pk).get_schemas(
                    ExternalDataSourceType.POSTGRES, _postgres_config(), self.team.pk
                )

        assert raised.value.message == message

    @parameterized.expand(
        [
            ("mutation_with_mutations_flag", "create_webhook", True, "gateway", "false"),
            ("mutation_without_mutations_flag", "create_webhook", False, "in process", None),
            ("read_without_mutations_flag", "get_webhook_info", False, "gateway", "true"),
        ]
    )
    def test_a_non_idempotent_call_needs_the_mutations_flag_to_reach_the_gateway(
        self, _name: str, method: str, mutations: bool, ran_in: str, idempotent_header: str | None
    ) -> None:
        handlers: dict[ConnectorAction, Handler] = {
            ConnectorAction.WEBHOOK_CREATE: lambda request, deadline: encode_webhook_creation(
                WebhookCreationResult(success=True, error="gateway")
            ),
            ConnectorAction.WEBHOOK_GET_INFO: lambda request, deadline: encode_webhook_info(
                ExternalWebhookInfo(exists=True, error="gateway")
            ),
        }
        stripe = SourceRegistry.get_source(ExternalDataSourceType.STRIPE)

        with (
            _gateway(handlers) as server,
            patch(FLAG_CHECK, side_effect=_flags(enabled=True, mutations=mutations)),
            patch.object(
                type(stripe), "create_webhook", return_value=WebhookCreationResult(success=True, error="in process")
            ),
            patch.object(
                type(stripe),
                "get_external_webhook_info",
                return_value=ExternalWebhookInfo(exists=True, error="in process"),
            ),
        ):
            result = getattr(get_executor(self.team.pk), method)(
                ExternalDataSourceType.STRIPE,
                stripe.parse_config(STRIPE_INPUTS),
                self.team.pk,
                "https://webhooks.example.com/hook",
            )

        assert result.error == ran_in
        assert server.idempotent_headers == ([] if idempotent_header is None else [idempotent_header])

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
            patch.object(type(source), "get_schemas", return_value=_schemas("in_process")),
        ):
            executor = RemoteExecutor(run_mutations_remotely=False)
            if expected_error is None:
                schemas = executor.get_schemas(ExternalDataSourceType.AMAZONCLOUDWATCH, config, self.team.pk)
                assert [schema.name for schema in schemas] == ["in_process"]
            else:
                with pytest.raises(expected_error):
                    executor.get_schemas(ExternalDataSourceType.AMAZONCLOUDWATCH, config, self.team.pk)
