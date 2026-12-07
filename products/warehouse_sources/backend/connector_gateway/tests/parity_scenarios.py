"""Scripted failures of the Postgres source, installed the same way in the test process and in the gateway worker.

`install` replaces the connection methods of `PostgresSource`. Each replacement reads the scenario file: when
the scenario names the method, it raises the scenario's exception, otherwise it returns a harmless result.
The test writes the file before each request, so one long-running worker serves every scenario.
"""

import json
import contextlib
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

from unittest.mock import patch

import psycopg
import sshtunnel

from products.warehouse_sources.backend.temporal.data_imports.sources.common.mixins import (
    DATABASE_HOST_NOT_ALLOWED_ERROR,
    HostNotAllowedError,
)
from products.warehouse_sources.backend.temporal.data_imports.sources.common.schema import SourceSchema
from products.warehouse_sources.backend.temporal.data_imports.sources.postgres.source import PostgresSource

SCENARIO_FILE_ENV = "CONNECTOR_GATEWAY_PARITY_SCENARIO_FILE"
DISCOVERED_TABLE = "orders"

GET_SCHEMAS = "get_schemas"
VALIDATE_FOR_ACCESS_METHOD = "validate_credentials_for_access_method"

SCENARIOS: dict[str, tuple[str, Callable[[], Exception]]] = {
    "postgres_auth_failure": (
        GET_SCHEMAS,
        lambda: psycopg.OperationalError(
            'connection failed: connection to server at "127.0.0.1", port 5432 failed: '
            'FATAL:  password authentication failed for user "app"'
        ),
    ),
    "host_not_allowed": (
        GET_SCHEMAS,
        lambda: HostNotAllowedError(f"{DATABASE_HOST_NOT_ALLOWED_ERROR}: the host resolves to a private address"),
    ),
    "ssh_tunnel_failure": (
        GET_SCHEMAS,
        lambda: sshtunnel.BaseSSHTunnelForwarderError("Could not establish session to SSH gateway"),
    ),
    "timeout": (GET_SCHEMAS, lambda: psycopg.errors.ConnectionTimeout("connection timeout expired")),
    "source_specific_non_retryable": (
        GET_SCHEMAS,
        lambda: psycopg.OperationalError('connection to server at "db.example.com" failed: branch is hibernated'),
    ),
    "not_implemented": (GET_SCHEMAS, lambda: NotImplementedError("Postgres has no schema discovery here")),
    "unsupported_character_in_credentials": (
        VALIDATE_FOR_ACCESS_METHOD,
        lambda: UnicodeEncodeError("latin-1", "pass’word", 4, 5, "ordinal not in range(256)"),
    ),
}


def write_scenario(path: Path, name: str | None) -> None:
    path.write_text(json.dumps({"scenario": name}))


def _current_scenario(path: Path) -> str | None:
    return json.loads(path.read_text())["scenario"]


def _harmless_result(method: str) -> Any:
    if method == GET_SCHEMAS:
        return [
            SourceSchema(
                name=DISCOVERED_TABLE,
                supports_incremental=False,
                supports_append=False,
                columns=[("id", "integer", False)],
            )
        ]
    if method in ("validate_credentials", VALIDATE_FOR_ACCESS_METHOD):
        return True, None
    if method == "get_endpoint_permissions":
        return {}
    return None


def _scripted(path: Path, method: str, *, refuse: bool) -> Callable[..., Any]:
    def run(*args: Any, **kwargs: Any) -> Any:
        if refuse:
            raise AssertionError(f"PostgresSource.{method} ran in the test process instead of the gateway worker")
        scenario = _current_scenario(path)
        if scenario is not None:
            target, build = SCENARIOS[scenario]
            if target == method:
                raise build()
        return _harmless_result(method)

    return run


@contextlib.contextmanager
def install(path: Path, *, refuse: bool = False) -> Iterator[None]:
    """`refuse=True` makes every replaced method fail, to prove that a call did not run in this process."""
    methods = [
        GET_SCHEMAS,
        "validate_credentials",
        VALIDATE_FOR_ACCESS_METHOD,
        "get_endpoint_permissions",
        "get_connection_metadata",
        "describe_pinned_schema",
    ]
    with contextlib.ExitStack() as stack:
        for method in methods:
            stack.enter_context(patch.object(PostgresSource, method, _scripted(path, method, refuse=refuse)))
        yield
