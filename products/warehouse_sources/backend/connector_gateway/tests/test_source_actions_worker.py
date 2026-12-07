"""The `source.*` handlers under the worker's own Django settings, which give the process a dummy database.

Each test runs `worker_runner.py` in a fresh interpreter, because `django.setup()` runs once per process and
this process already runs it with the test settings.
"""

import os
import sys
import json
import uuid
import secrets
import subprocess
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest

from django.conf import settings
from django.test import SimpleTestCase

import psycopg
from psycopg import sql

from products.warehouse_sources.backend.connector_gateway.codecs import (
    decode_connection_metadata,
    decode_credential_check,
    decode_host_checks,
    decode_schemas,
)
from products.warehouse_sources.backend.connector_gateway.contract import (
    ACTIONS,
    ActionRequest,
    ActionResponse,
    ConnectorAction,
    GatewayErrorKind,
    ResolvedConfig,
    TeamContext,
    decode_response,
    encode_request,
)
from products.warehouse_sources.backend.connector_gateway.source_args import (
    GetConnectionMetadataArgs,
    GetSchemasArgs,
    HostChecksArgs,
    ValidateCredentialsArgs,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.common.registry import SourceRegistry
from products.warehouse_sources.backend.types import ExternalDataSourceType

REPO_ROOT = Path(__file__).resolve().parents[5]
RUNNER = Path(__file__).with_name("worker_runner.py")
TEAM_ID = 7
# The variables that the worker's settings or the sources read, which must not leak in from the test run.
_WORKER_ENV_BLOCKED = {"DEBUG", "TEST", "DATABASE_URL", "REDIS_URL", "SECRET_KEY", "CLICKHOUSE_HOST", "KAFKA_HOSTS"}


def _run_runner(payload: dict[str, Any]) -> Any:
    env = {key: value for key, value in os.environ.items() if key not in _WORKER_ENV_BLOCKED}
    env.update(DJANGO_SETTINGS_MODULE="posthog.settings.connector_gateway", PYTHONPATH=str(REPO_ROOT))
    env["REPO_ROOT"] = str(REPO_ROOT)
    completed = subprocess.run(
        [sys.executable, str(RUNNER)],
        input=json.dumps(payload),
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=600,
    )
    assert completed.returncode == 0, completed.stderr[-4000:]
    return json.loads(completed.stdout.strip().splitlines()[-1])


def _request(
    action: ConnectorAction, source_type: str, job_inputs: dict[str, Any], args: dict[str, Any]
) -> ActionRequest:
    return ActionRequest(
        request_id=f"req-{uuid.uuid4().hex[:8]}",
        action=action,
        team=TeamContext(team_id=TEAM_ID, organization_id="org-1", region="us", managed_warehouse_target=None),
        config=ResolvedConfig(source_type=source_type, job_inputs=job_inputs, integrations=[], api_version=None),
        args=args,
        deadline_seconds=ACTIONS[action].timeout_seconds,
    )


def _dispatch(requests: list[ActionRequest], *, allow_hosts: list[str]) -> list[ActionResponse]:
    outcomes = _run_runner(
        {
            "mode": "requests",
            "requests": [encode_request(request).decode() for request in requests],
            "allow_hosts": allow_hosts,
        }
    )
    return [decode_response(outcome["response"].encode()) for outcome in outcomes]


class TestWorkerSettings(SimpleTestCase):
    def test_a_source_that_reads_the_database_fails_loudly_and_the_attempt_is_recorded(self) -> None:
        outcome = _run_runner({"mode": "orm_probe"})

        error = decode_response(outcome["response"].encode()).error
        assert error is not None
        assert error.kind == GatewayErrorKind.INTERNAL
        assert error.exception_type == "django.core.exceptions.ImproperlyConfigured"
        assert "has no database" in error.message
        assert {event["kind"] for event in outcome["events"]} == {"database"}

    def test_no_source_reads_the_database_before_it_tries_the_network(self) -> None:
        report = _run_runner({"mode": "sweep"})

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
        failed = {name: result for name, result in ran.items() if result["outcome"] in {"internal", "crashed"}}

        assert touched_database == {}
        assert failed == {}
        # The sweep must still be a sweep: most sources get as far as the network with a placeholder config.
        assert len(reached_network) > len(ran) // 2, f"skipped: {skipped}"


@contextmanager
def _local_postgres_database(*, password: str) -> Iterator[dict[str, Any]]:
    """A database and a login role in the Postgres server that the tests use, or a skip when there is none."""
    admin = settings.DATABASES["default"]
    host = admin.get("HOST") or "localhost"
    suffix = secrets.token_hex(4)
    name = role = f"gateway_e2e_{suffix}"
    try:
        connection = psycopg.connect(
            host=host,
            port=admin.get("PORT") or 5432,
            user=admin["USER"],
            password=admin["PASSWORD"],
            dbname="postgres",
            autocommit=True,
            connect_timeout=5,
        )
    except psycopg.OperationalError as error:
        pytest.skip(f"no Postgres server to connect to: {error}")
    with connection:
        connection.execute(
            sql.SQL("CREATE ROLE {} LOGIN PASSWORD {}").format(sql.Identifier(role), sql.Literal(password))
        )
        connection.execute(sql.SQL("CREATE DATABASE {} OWNER {}").format(sql.Identifier(name), sql.Identifier(role)))
        try:
            with psycopg.connect(
                host=host,
                port=admin.get("PORT") or 5432,
                user=role,
                password=password,
                dbname=name,
                autocommit=True,
            ) as owner:
                owner.execute(
                    "CREATE TABLE orders (id integer PRIMARY KEY, updated_at timestamptz NOT NULL, note text)"
                )
                owner.execute("CREATE TABLE customers (id integer PRIMARY KEY, name text)")
                owner.execute("INSERT INTO orders VALUES (1, now(), 'first'), (2, now(), NULL)")
            yield {
                "host": host,
                "port": str(admin.get("PORT") or 5432),
                "database": name,
                "user": role,
                "password": password,
                "schema": "public",
            }
        finally:
            connection.execute(sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(name)))
            connection.execute(sql.SQL("DROP ROLE IF EXISTS {}").format(sql.Identifier(role)))


class TestPostgresEndToEnd(SimpleTestCase):
    """The handlers against a real Postgres server give what the source returns in this process."""

    def setUp(self) -> None:
        super().setUp()
        self.source: Any = SourceRegistry.get_source(ExternalDataSourceType.POSTGRES)
        self.database = self.enterContext(_local_postgres_database(password="correct-" + secrets.token_hex(6)))
        self.allow_hosts = [self.database["host"]]

    def _request(self, action: ConnectorAction, args: dict[str, Any], **job_inputs: Any) -> ActionRequest:
        return _request(action, "Postgres", {**self.database, **job_inputs}, args)

    def test_validating_credentials_gives_the_same_answer_as_the_source(self) -> None:
        wrong = {"password": "wrong-password"}
        requests = [
            self._request(ConnectorAction.SOURCE_VALIDATE_CREDENTIALS, ValidateCredentialsArgs().as_args()),
            self._request(ConnectorAction.SOURCE_VALIDATE_CREDENTIALS, ValidateCredentialsArgs().as_args(), **wrong),
            self._request(
                ConnectorAction.SOURCE_VALIDATE_CREDENTIALS,
                ValidateCredentialsArgs(schema_name="orders").as_args(),
            ),
            self._request(
                ConnectorAction.SOURCE_VALIDATE_CREDENTIALS,
                ValidateCredentialsArgs(access_method="direct", require_ssl=False).as_args(),
                **wrong,
            ),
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

        responses = _dispatch(requests, allow_hosts=self.allow_hosts)

        assert [decode_credential_check(response.result) for response in responses] == expected
        assert expected[0] == (True, None)
        assert expected[1][0] is False and expected[1][1]

    def test_getting_schemas_gives_the_same_schemas_as_the_source(self) -> None:
        config = self.source.parse_config(self.database)
        expected_all = self.source.get_schemas(config, TEAM_ID)
        expected_one = self.source.get_schemas(config, TEAM_ID, names=["orders"])

        responses = _dispatch(
            [
                self._request(ConnectorAction.SOURCE_GET_SCHEMAS, GetSchemasArgs().as_args()),
                self._request(ConnectorAction.SOURCE_GET_SCHEMAS, GetSchemasArgs(names=["orders"]).as_args()),
            ],
            allow_hosts=self.allow_hosts,
        )

        assert decode_schemas(responses[0].result) == expected_all
        assert decode_schemas(responses[1].result) == expected_one
        assert sorted(schema.name for schema in expected_all) == ["customers", "orders"]
        assert [schema.name for schema in expected_one] == ["orders"]

    def test_the_connection_metadata_and_the_host_checks_give_the_same_answers_as_the_source(self) -> None:
        config = self.source.parse_config(self.database)
        responses = _dispatch(
            [
                self._request(ConnectorAction.SOURCE_GET_CONNECTION_METADATA, GetConnectionMetadataArgs().as_args()),
                self._request(ConnectorAction.SOURCE_HOST_CHECKS, HostChecksArgs().as_args()),
            ],
            allow_hosts=self.allow_hosts,
        )

        assert decode_connection_metadata(responses[0].result) == self.source.get_connection_metadata(config, TEAM_ID)
        checks = decode_host_checks(responses[1].result)
        assert checks.ssh_tunnel == self.source.ssh_tunnel_is_valid(config, TEAM_ID)
        assert checks.host == self.source.is_database_host_valid(config.host, TEAM_ID, using_ssh_tunnel=False)
