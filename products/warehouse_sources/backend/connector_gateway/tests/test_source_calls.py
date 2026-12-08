import time
import datetime as dt
import threading
from types import SimpleNamespace
from typing import Any

from unittest.mock import MagicMock, patch

from django.core.exceptions import ImproperlyConfigured
from django.test import SimpleTestCase, override_settings

from botocore.exceptions import ClientError
from parameterized import parameterized

from posthog.integrations import IntegrationManager

from products.warehouse_sources.backend.connector_gateway.contract import (
    ActionRequest,
    ConnectorAction,
    IntegrationSnapshot,
    ManagedWarehouseEndpoint,
    ResolvedConfig,
    SourceError,
    SourceErrorCode,
    TeamContext,
    TokenRefreshRequired,
    ValidateArgs,
    build_request,
)
from products.warehouse_sources.backend.connector_gateway.snapshot_backend import UnsupportedSnapshotOperation
from products.warehouse_sources.backend.connector_gateway.source_calls import (
    CUSTOM_OAUTH2_UNSUPPORTED_MESSAGE,
    SourceCallFailed,
    source_call,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.common.aws_auth import resolve_aws_credentials
from products.warehouse_sources.backend.temporal.data_imports.sources.common.gateway_context import (
    current_gateway_context,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.common.mixins import resolve_safe_host
from products.warehouse_sources.backend.temporal.data_imports.sources.common.registry import SourceRegistry
from products.warehouse_sources.backend.types import ExternalDataSourceType

TEAM_ID = 7
FAKE_SOURCE_TYPE = "GatewayFake"
TENANT_HOST = "acme.dw.us.postwh.com"
INGRESS_ADDRESS = "10.1.0.1"
MANAGED_SETTINGS = {"CLOUD_DEPLOYMENT": "US", "MANAGED_WAREHOUSE_INGRESS_IPS": INGRESS_ADDRESS}


class BrokenConfigSource:
    source_type = "BadConfig"

    def parse_config(self, job_inputs: dict[str, Any]) -> SimpleNamespace:
        raise ValueError(f"host {job_inputs['host']!r} is not text")

    def get_non_retryable_errors(self) -> dict[str, str | None]:
        return {}


class FakeSource:
    source_type = FAKE_SOURCE_TYPE

    def parse_config(self, job_inputs: dict[str, Any]) -> SimpleNamespace:
        return SimpleNamespace(**job_inputs)

    def get_non_retryable_errors(self) -> dict[str, str | None]:
        return {"password authentication failed": None}


def _request(**overrides: Any) -> ActionRequest:
    config_values: dict[str, Any] = {
        "source_type": FAKE_SOURCE_TYPE,
        "job_inputs": {"host": "db.example.com"},
        "integrations": [],
        "api_version": None,
    }
    config_values.update(overrides.pop("config", {}))
    team_values: dict[str, Any] = {
        "team_id": TEAM_ID,
        "organization_id": "org-1",
        "region": "us",
        "managed_warehouse_target": None,
    }
    team_values.update(overrides.pop("team", {}))
    return build_request(
        action=ConnectorAction.SOURCE_VALIDATE,
        args=ValidateArgs(),
        request_id="req-1",
        team=TeamContext(**team_values),
        config=ResolvedConfig(**config_values),
        deadline_seconds=10,
    )


class TestSourceCall(SimpleTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.enterContext(patch.dict(SourceRegistry._sources, {FAKE_SOURCE_TYPE: FakeSource()}))

    def test_the_block_serves_the_source_the_config_and_the_integration_rows_of_the_request(self) -> None:
        snapshot = IntegrationSnapshot(
            id=11,
            reference="integration:11",
            kind="resend",
            integration_id="acct-1",
            auth_type="oauth",
            config={},
            sensitive_config={"access_token": "token"},
            errors="",
        )

        with source_call(_request(config={"integrations": [snapshot], "api_version": "v2"})) as call:
            row = IntegrationManager.any.get(TEAM_ID, 11)
            context = current_gateway_context(TEAM_ID)

        assert call.config.host == "db.example.com"
        assert (call.team_id, call.api_version) == (TEAM_ID, "v2")
        assert row.sensitive_config["access_token"] == "token"
        assert context is not None and context.organization_id == "org-1"

    def test_the_block_restores_what_it_installed(self) -> None:
        with source_call(_request()):
            pass

        assert current_gateway_context(TEAM_ID) is None
        with self.assertRaises(Exception):
            IntegrationManager.any.get(TEAM_ID, 11)

    @parameterized.expand(
        [
            ("unknown_source_type", {"source_type": "NotASource"}, "Unknown source type: NotASource"),
            (
                "config_that_does_not_parse",
                {"job_inputs": {"host": 1}, "source_type": "BadConfig"},
                "Invalid source config.",
            ),
        ]
    )
    def test_a_request_that_cannot_build_its_source_is_invalid_input(
        self, _name: str, config: dict[str, Any], message: str
    ) -> None:
        self.enterContext(patch.dict(SourceRegistry._sources, {"BadConfig": BrokenConfigSource()}))

        with self.assertRaises(SourceCallFailed) as raised, source_call(_request(config=config)):
            pass

        error = raised.exception.error
        assert (error.code, error.user_message, error.http_status) == (SourceErrorCode.INVALID_INPUT, message, 400)
        assert error.exception_type is not None

    @parameterized.expand(
        [
            ("integration_id_guarded", "auth_oauth2_integration_id", True, True),
            ("client_secret_guarded", "auth_oauth2_client_secret", True, True),
            ("refresh_token_guarded", "auth_oauth2_refresh_token", True, True),
            ("integration_id_without_the_guard", "auth_oauth2_integration_id", False, False),
        ]
    )
    def test_a_custom_source_with_oauth2_credentials_is_refused_only_for_a_call_that_needs_the_database(
        self, _name: str, field: str, guard: bool, refused: bool
    ) -> None:
        custom = FakeSource()
        custom.source_type = ExternalDataSourceType.CUSTOM
        self.enterContext(patch.dict(SourceRegistry._sources, {FAKE_SOURCE_TYPE: custom}))
        request = _request(config={"job_inputs": {"host": "x", field: "a-value"}})

        if refused:
            with self.assertRaises(SourceCallFailed) as raised, source_call(request, guard_custom_oauth2=guard):
                pass
            error = raised.exception.error
            assert (error.code, error.user_message) == (
                SourceErrorCode.NOT_SUPPORTED,
                CUSTOM_OAUTH2_UNSUPPORTED_MESSAGE,
            )
        else:
            with source_call(request, guard_custom_oauth2=guard) as call:
                assert call.config.host == "x"

    def test_a_call_that_takes_no_config_does_not_parse_one(self) -> None:
        # The account picker runs before the config holds the account id that some sources require.
        self.enterContext(patch.dict(SourceRegistry._sources, {"BadConfig": BrokenConfigSource()}))
        request = _request(config={"source_type": "BadConfig"})

        with source_call(request, parse_config=False) as call:
            assert call.config is None

    def test_a_second_call_waits_for_the_first_to_leave_the_block(self) -> None:
        first_inside, release_first, second_inside = threading.Event(), threading.Event(), threading.Event()

        def first() -> None:
            with source_call(_request()):
                first_inside.set()
                release_first.wait(timeout=10)

        def second() -> None:
            first_inside.wait(timeout=10)
            with source_call(_request()):
                second_inside.set()

        threads = [threading.Thread(target=first), threading.Thread(target=second)]
        for thread in threads:
            thread.start()
        first_inside.wait(timeout=10)

        assert not second_inside.wait(timeout=0.3)
        release_first.set()
        for thread in threads:
            thread.join(timeout=10)
        assert second_inside.is_set()

    @parameterized.expand(
        [
            ("source_returns_normally", False),
            ("source_raises_another_error_after_catching_it", True),
        ]
    )
    def test_a_refresh_that_the_source_caught_is_still_a_refresh_request(self, _name: str, raises: bool) -> None:
        expired = IntegrationSnapshot(
            id=11,
            reference="integration:11",
            kind="resend",
            integration_id="acct-1",
            auth_type="oauth",
            config={"expires_in": 3600, "refreshed_at": int(time.time()) - 7200},
            sensitive_config={"access_token": "old", "refresh_token": "refresh"},
            errors="",
        )

        with (
            self.assertRaises(TokenRefreshRequired) as raised,
            source_call(_request(config={"integrations": [expired]})),
        ):
            try:
                IntegrationManager.resend.oauth.refresh_access_token(TEAM_ID, 11, stale_access_token=None)
            except TokenRefreshRequired:
                pass
            if raises:
                raise ValueError("could not validate the credentials")

        assert raised.exception.integration_id == 11

    def test_an_exception_that_a_classifier_names_leaves_the_block_as_its_source_error(self) -> None:
        named = SourceError(
            code=SourceErrorCode.INVALID_INPUT, user_message="Fix the manifest.", retryable=False, http_status=400
        )

        with (
            self.assertRaises(SourceCallFailed) as raised,
            source_call(_request(), classifier=lambda error, source: named),
        ):
            raise ValueError("raw text")

        assert raised.exception.error == named

    def test_an_exception_that_no_rule_names_propagates_for_the_dispatcher(self) -> None:
        with self.assertRaises(ValueError), source_call(_request(), classifier=lambda error, source: None):
            raise ValueError("raw text")

    @parameterized.expand(
        [
            ("the_dummy_database", ImproperlyConfigured("settings.DATABASES is improperly configured")),
            ("a_write_to_the_integration_rows", UnsupportedSnapshotOperation("cannot run create on integration rows")),
        ]
    )
    def test_a_call_that_needs_a_store_the_worker_lacks_is_never_classified(self, _name: str, error: Exception) -> None:
        wrapper = RuntimeError("could not validate")
        wrapper.__cause__ = error

        with (
            self.assertRaises(RuntimeError),
            source_call(_request(), classifier=lambda raised, source: self.fail("classified")),
        ):
            raise wrapper

    def test_a_token_refresh_in_the_exception_chain_wins_over_the_classifier(self) -> None:
        try:
            raise TokenRefreshRequired(5)
        except TokenRefreshRequired as refresh:
            wrapper = RuntimeError("the vendor call failed")
            wrapper.__cause__ = refresh

        with (
            self.assertRaises(TokenRefreshRequired) as raised,
            source_call(_request(), classifier=lambda error, source: None),
        ):
            raise wrapper

        assert raised.exception.integration_id == 5

    @parameterized.expand(
        [
            (
                "the_teams_own_host_on_its_port",
                ManagedWarehouseEndpoint(host=TENANT_HOST, ports=[5432], ingress_ips=[INGRESS_ADDRESS]),
                TENANT_HOST,
                5432,
                INGRESS_ADDRESS,
                True,
            ),
            (
                "another_tenant_host",
                ManagedWarehouseEndpoint(host=TENANT_HOST, ports=[5432], ingress_ips=[INGRESS_ADDRESS]),
                "globex.dw.us.postwh.com",
                5432,
                INGRESS_ADDRESS,
                False,
            ),
            (
                "a_port_the_endpoint_does_not_serve",
                ManagedWarehouseEndpoint(host=TENANT_HOST, ports=[5432], ingress_ips=[INGRESS_ADDRESS]),
                TENANT_HOST,
                443,
                INGRESS_ADDRESS,
                False,
            ),
            (
                "an_address_outside_the_ingress_set",
                ManagedWarehouseEndpoint(host=TENANT_HOST, ports=[5432], ingress_ips=[INGRESS_ADDRESS]),
                TENANT_HOST,
                5432,
                "10.9.9.9",
                False,
            ),
            ("a_team_without_a_managed_warehouse", None, TENANT_HOST, 5432, INGRESS_ADDRESS, False),
        ]
    )
    @override_settings(**MANAGED_SETTINGS)
    def test_the_host_guard_uses_the_managed_warehouse_that_django_sent(
        self,
        _name: str,
        endpoint: ManagedWarehouseEndpoint | None,
        host: str,
        port: int,
        resolved_address: str,
        exempt: bool,
    ) -> None:
        with (
            patch(
                "products.warehouse_sources.backend.temporal.data_imports.sources.common.mixins.socket.getaddrinfo",
                return_value=[(None, None, None, None, (resolved_address, 0))],
            ),
            source_call(_request(team={"managed_warehouse_target": endpoint})),
        ):
            resolution = resolve_safe_host(host, TEAM_ID, port=port, source_type="postgres")

        assert (resolution.connect_host == resolved_address) is exempt


ROLE_ARN = "arn:aws:iam::123456789012:role/posthog-reader"
OUR_ROLE_ARN = "arn:aws:iam::000000000000:role/posthog-external-warehouse-sources"


def _assumed(suffix: str) -> dict[str, Any]:
    expires = dt.datetime.now(dt.UTC) + dt.timedelta(hours=1)
    return {
        "Credentials": {
            "AccessKeyId": f"ASIA{suffix}",
            "SecretAccessKey": f"secret-{suffix}",
            "SessionToken": f"token-{suffix}",
            "Expiration": expires,
        }
    }


@override_settings(WAREHOUSE_SOURCES_AWS_ROLE_ARN=OUR_ROLE_ARN)
class TestAwsRoleInTheWorker(SimpleTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.enterContext(patch.dict(SourceRegistry._sources, {FAKE_SOURCE_TYPE: FakeSource()}))

    def test_the_role_is_assumed_from_the_integration_row_and_the_organization_that_django_sent(self) -> None:
        snapshot = IntegrationSnapshot(
            id=21,
            reference="integration:21",
            kind="aws-warehouse-sources",
            integration_id="reader",
            auth_type="",
            config={"name": "reader", "aws_role_arn": ROLE_ARN},
            sensitive_config={},
            errors="",
        )
        denied = ClientError({"Error": {"Code": "AccessDenied", "Message": ""}}, "AssumeRole")
        client = MagicMock()
        client.return_value.assume_role.side_effect = [_assumed("OURS"), denied, _assumed("CUSTOMER")]
        auth = SimpleNamespace(selection="role", aws_integration_id=21)

        with (
            patch("boto3.client", client),
            source_call(
                _request(team={"organization_id": "organization-sent-by-django"}, config={"integrations": [snapshot]})
            ),
        ):
            credentials = resolve_aws_credentials(auth, TEAM_ID, ("config:Get*",)).get_frozen_credentials()

        assert credentials.access_key == "ASIACUSTOMER"
        customer_call = client.return_value.assume_role.call_args_list[2].kwargs
        assert customer_call["ExternalId"] == "posthog-organization-sent-by-django"
