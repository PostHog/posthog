import os
import sys
import uuid
import tempfile
import subprocess
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import IO, Any, ClassVar

from posthog.test.base import APIBaseTest
from unittest.mock import patch

from django.test import override_settings

from parameterized import parameterized

from products.warehouse_sources.backend.connector_gateway.tests.parity_scenarios import (
    DISCOVERED_TABLE,
    GET_SCHEMAS,
    SCENARIO_FILE_ENV,
    SCENARIOS,
    install,
    write_scenario,
)
from products.warehouse_sources.backend.facade.models import ExternalDataSchema, ExternalDataSource

REPO_ROOT = Path(__file__).resolve().parents[5]
RUNNER = Path(__file__).with_name("gateway_server_runner.py")
JWT_KEY = "connector-gateway-parity-test-signing-key"
FLAG_CHECK = "products.warehouse_sources.backend.connector_gateway.remote_executor.feature_enabled_or_false"
# The variables that the worker's settings or the sources read, which must not leak in from the test run.
_WORKER_ENV_BLOCKED = {"DEBUG", "TEST", "DATABASE_URL", "REDIS_URL", "SECRET_KEY", "CLICKHOUSE_HOST", "KAFKA_HOSTS"}

POSTGRES_INPUTS = {
    "host": "localhost",
    "port": 5432,
    "database": "app",
    "user": "app",
    "password": "secret",
    "schema": "public",
}


def _database_schema(test: "TestRemoteExecutorParity") -> Any:
    return test.client.post(
        f"/api/environments/{test.team.pk}/external_data_sources/database_schema/",
        data={"source_type": "Postgres", **POSTGRES_INPUTS},
        format="json",
    )


def _setup(test: "TestRemoteExecutorParity") -> Any:
    return test.client.post(
        f"/api/environments/{test.team.pk}/external_data_sources/setup/",
        data={"source_type": "Postgres", "prefix": "parity", "payload": POSTGRES_INPUTS},
        format="json",
    )


def _refresh_schemas(test: "TestRemoteExecutorParity") -> Any:
    source = test.postgres_source()
    return test.client.post(f"/api/environments/{test.team.pk}/external_data_sources/{source.pk}/refresh_schemas/")


def _incremental_fields(test: "TestRemoteExecutorParity") -> Any:
    source = test.postgres_source()
    schema = ExternalDataSchema.objects.create(
        name=DISCOVERED_TABLE, team_id=test.team.pk, source=source, should_sync=False
    )
    return test.client.post(f"/api/environments/{test.team.pk}/external_data_schemas/{schema.pk}/incremental_fields/")


VIEWS: dict[str, Callable[["TestRemoteExecutorParity"], Any]] = {
    "database_schema": _database_schema,
    "setup": _setup,
    "refresh_schemas": _refresh_schemas,
    "incremental_fields": _incremental_fields,
}
# Only these views check the credentials with the access method before discovery.
_ACCESS_METHOD_VIEWS = ("database_schema", "setup")

CASES = [
    (f"{view}_{scenario}", view, scenario)
    for scenario, (method, _) in SCENARIOS.items()
    for view in (VIEWS if method == GET_SCHEMAS else _ACCESS_METHOD_VIEWS)
]


class TestRemoteExecutorParity(APIBaseTest):
    worker: ClassVar[subprocess.Popen[str]]
    worker_log: ClassVar[IO[str]]
    scenario_dir: ClassVar[tempfile.TemporaryDirectory[str]]
    scenario_file: ClassVar[Path]
    gateway_url: ClassVar[str]

    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        cls.scenario_dir = tempfile.TemporaryDirectory()
        cls.scenario_file = Path(cls.scenario_dir.name) / "scenario.json"
        write_scenario(cls.scenario_file, None)
        cls.worker_log = tempfile.TemporaryFile(mode="w+")
        env = {key: value for key, value in os.environ.items() if key not in _WORKER_ENV_BLOCKED}
        env.update(
            DJANGO_SETTINGS_MODULE="posthog.settings.connector_gateway",
            PYTHONPATH=str(REPO_ROOT),
            REPO_ROOT=str(REPO_ROOT),
            CONNECTOR_GATEWAY_JWT_SECRETS=JWT_KEY,
            **{SCENARIO_FILE_ENV: str(cls.scenario_file)},
        )
        cls.worker = subprocess.Popen(
            [sys.executable, str(RUNNER)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=cls.worker_log,
            cwd=REPO_ROOT,
            env=env,
            text=True,
        )
        assert cls.worker.stdout is not None
        port = cls.worker.stdout.readline().strip()
        if not port:
            cls.worker_log.seek(0)
            raise RuntimeError(f"the gateway worker did not start: {cls.worker_log.read()[-4000:]}")
        cls.gateway_url = f"grpc://127.0.0.1:{port}"

    @classmethod
    def tearDownClass(cls) -> None:
        assert cls.worker.stdin is not None
        cls.worker.stdin.close()
        cls.worker.wait(timeout=30)
        cls.worker_log.close()
        cls.scenario_dir.cleanup()
        super().tearDownClass()

    def postgres_source(self) -> ExternalDataSource:
        return ExternalDataSource.objects.create(
            team_id=self.team.pk,
            source_id=str(uuid.uuid4()),
            connection_id=str(uuid.uuid4()),
            destination_id=str(uuid.uuid4()),
            source_type="Postgres",
            created_by=self.user,
            prefix="parity",
            job_inputs=POSTGRES_INPUTS,
        )

    @contextmanager
    def _gateway(self, *, remote: bool) -> Iterator[None]:
        # Both paths run with DEBUG on, because the plain grpc:// URL of the test worker needs it.
        if not remote:
            with override_settings(DEBUG=True):
                yield
            return
        with (
            override_settings(
                CONNECTOR_GATEWAY_URL=self.gateway_url, CONNECTOR_GATEWAY_JWT_SECRETS=JWT_KEY, DEBUG=True
            ),
            patch(FLAG_CHECK, return_value=True),
        ):
            yield

    def _respond(self, view: str, scenario: str, *, remote: bool) -> Any:
        write_scenario(self.scenario_file, scenario)
        # On the remote path the replaced methods fail in this process, so a call that did not reach the
        # worker fails the test.
        with install(self.scenario_file, refuse=remote), self._gateway(remote=remote):
            return VIEWS[view](self)

    @parameterized.expand(CASES)
    def test_a_scripted_failure_gives_the_same_response_in_process_and_through_the_gateway(
        self, _name: str, view: str, scenario: str
    ) -> None:
        in_process = self._respond(view, scenario, remote=False)
        through_gateway = self._respond(view, scenario, remote=True)

        assert in_process.status_code >= 400, in_process.json()
        assert (through_gateway.status_code, through_gateway.json()) == (in_process.status_code, in_process.json())
