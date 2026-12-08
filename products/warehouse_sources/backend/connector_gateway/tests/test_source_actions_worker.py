"""The `source.*` handlers under the worker's own Django settings, which give the process a dummy database.

Each test runs `worker_runner.py` in a fresh interpreter, because `django.setup()` runs once per process and
this process already runs it with the test settings.
"""

import secrets
from typing import Any

from django.test import SimpleTestCase

from products.warehouse_sources.backend.connector_gateway.contract import (
    ActionArgs,
    ActionResponse,
    ConnectionMetadataArgs,
    ConnectionMetadataResult,
    ConnectorAction,
    DiscoverSchemasArgs,
    DiscoverSchemasResult,
    SourceError,
    SourceErrorCode,
    ValidateArgs,
    ValidateResult,
    decode_response,
)
from products.warehouse_sources.backend.connector_gateway.source_models import schema_from_contract
from products.warehouse_sources.backend.connector_gateway.tests.worker_harness import (
    TEAM_ID,
    dispatch_requests,
    local_postgres_database,
    request_of,
    run_runner,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.common.registry import SourceRegistry
from products.warehouse_sources.backend.types import ExternalDataSourceType


class TestWorkerSettings(SimpleTestCase):
    def test_a_source_that_reads_the_database_fails_loudly_and_the_attempt_is_recorded(self) -> None:
        outcome = run_runner({"mode": "orm_probe"})

        error = decode_response(outcome["response"].encode()).error
        assert isinstance(error, SourceError)
        assert error.code == SourceErrorCode.UNEXPECTED
        assert error.exception_type == "ImproperlyConfigured"
        assert {event["kind"] for event in outcome["events"]} == {"database"}

    def test_no_source_reads_the_database_before_it_tries_the_network(self) -> None:
        report = run_runner({"mode": "sweep"})

        ran = {name: result for name, result in report.items() if result["outcome"] not in {"native_driver"}}
        skipped = sorted(name for name, result in report.items() if result["outcome"] == "native_driver")
        reached_network = [
            name for name, result in ran.items() if any(e["kind"] == "network" for e in result["events"])
        ]
        touched_database = {
            name: [event["detail"] for event in result["events"] if event["kind"] == "database"]
            for name, result in ran.items()
            if any(event["kind"] == "database" for event in result["events"])
        }
        failed = {
            name: result
            for name, result in ran.items()
            if result["outcome"] == "crashed"
            or result["outcome"].startswith("transport:")
            or result["outcome"] == "source:unexpected"
        }

        assert touched_database == {}
        assert failed == {}
        # The sweep must still be a sweep: most sources get as far as the network with a placeholder config.
        assert len(reached_network) > len(ran) // 2, f"skipped: {skipped}"


class TestPostgresEndToEnd(SimpleTestCase):
    """The handlers against a real Postgres server give what the source returns in this process."""

    def setUp(self) -> None:
        super().setUp()
        self.source: Any = SourceRegistry.get_source(ExternalDataSourceType.POSTGRES)
        self.database = self.enterContext(local_postgres_database(password="correct-" + secrets.token_hex(6)))
        self.allow_hosts = [self.database["host"]]

    def _request(self, action: ConnectorAction, args: ActionArgs, **job_inputs: Any) -> Any:
        return request_of(action, "Postgres", {**self.database, **job_inputs}, args)

    def _validated(self, response: ActionResponse) -> tuple[bool, str | None]:
        assert isinstance(response.result, ValidateResult)
        return response.result.valid, response.result.message

    def test_validating_credentials_gives_the_same_answer_as_the_source(self) -> None:
        wrong = {"password": "wrong-password"}
        requests = [
            self._request(ConnectorAction.SOURCE_VALIDATE, ValidateArgs()),
            self._request(ConnectorAction.SOURCE_VALIDATE, ValidateArgs(), **wrong),
            self._request(ConnectorAction.SOURCE_VALIDATE, ValidateArgs(schema_name="orders")),
            self._request(ConnectorAction.SOURCE_VALIDATE, ValidateArgs(access_method="direct"), **wrong),
        ]
        expected = [
            self.source.validate_credentials(
                self.source.parse_config({**self.database, **overrides}), TEAM_ID, **kwargs
            )
            for overrides, kwargs in (({}, {}), (wrong, {}), ({}, {"schema_name": "orders"}))
        ]
        expected.append(
            self.source.validate_credentials_for_access_method(
                self.source.parse_config({**self.database, **wrong}), TEAM_ID, "direct"
            )
        )

        responses = dispatch_requests(requests, allow_hosts=self.allow_hosts)

        assert [self._validated(response) for response in responses] == expected
        assert expected[0] == (True, None)
        assert expected[1][0] is False and expected[1][1]

    def test_discovering_schemas_gives_the_same_schemas_as_the_source(self) -> None:
        config = self.source.parse_config(self.database)
        expected_all = self.source.get_schemas(config, TEAM_ID)
        expected_one = self.source.get_schemas(config, TEAM_ID, names=["orders"])

        responses = dispatch_requests(
            [
                self._request(ConnectorAction.SOURCE_DISCOVER_SCHEMAS, DiscoverSchemasArgs()),
                self._request(ConnectorAction.SOURCE_DISCOVER_SCHEMAS, DiscoverSchemasArgs(names=["orders"])),
            ],
            allow_hosts=self.allow_hosts,
        )

        results = [response.result for response in responses]
        assert all(isinstance(result, DiscoverSchemasResult) for result in results)
        assert [schema_from_contract(s) for s in results[0].schemas] == expected_all  # type: ignore[union-attr]
        assert [schema_from_contract(s) for s in results[1].schemas] == expected_one  # type: ignore[union-attr]
        assert sorted(schema.name for schema in expected_all) == ["customers", "orders"]
        assert [schema.name for schema in expected_one] == ["orders"]

    def test_the_connection_metadata_gives_the_same_answer_as_the_source(self) -> None:
        config = self.source.parse_config(self.database)

        (response,) = dispatch_requests(
            [self._request(ConnectorAction.SOURCE_GET_CONNECTION_METADATA, ConnectionMetadataArgs())],
            allow_hosts=self.allow_hosts,
        )

        assert isinstance(response.result, ConnectionMetadataResult)
        assert response.result.metadata == self.source.get_connection_metadata(config, TEAM_ID)

    def test_a_wrong_password_in_schema_discovery_is_classified_as_invalid_credentials(self) -> None:
        (response,) = dispatch_requests(
            [self._request(ConnectorAction.SOURCE_DISCOVER_SCHEMAS, DiscoverSchemasArgs(), password="wrong-password")],
            allow_hosts=self.allow_hosts,
        )

        assert isinstance(response.error, SourceError)
        assert (response.error.code, response.error.http_status) == (SourceErrorCode.INVALID_CREDENTIALS, 400)
        assert "wrong-password" not in response.error.user_message
