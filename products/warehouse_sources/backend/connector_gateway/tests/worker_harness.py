"""What the tests of the connector gateway handlers under the worker's settings share.

`run_runner` starts `worker_runner.py` in a fresh interpreter with the worker's Django settings, which give the
process a dummy database. `local_postgres_database` gives a database and a login role in the Postgres server
that the tests use, or skips the test when there is none.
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

import psycopg
from psycopg import sql

from products.warehouse_sources.backend.connector_gateway.contract import (
    ACTIONS,
    ActionArgs,
    ActionRequest,
    ActionResponse,
    ConnectorAction,
    ResolvedConfig,
    TeamContext,
    build_request,
    decode_response,
    encode_request,
)

REPO_ROOT = Path(__file__).resolve().parents[5]
RUNNER = Path(__file__).with_name("worker_runner.py")
TEAM_ID = 7
# The variables that the worker's settings or the sources read, which must not leak in from the test run.
WORKER_ENV_BLOCKED = {"DEBUG", "TEST", "DATABASE_URL", "REDIS_URL", "SECRET_KEY", "CLICKHOUSE_HOST", "KAFKA_HOSTS"}


def run_runner(payload: dict[str, Any]) -> Any:
    env = {key: value for key, value in os.environ.items() if key not in WORKER_ENV_BLOCKED}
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


def request_of(
    action: ConnectorAction, source_type: str, job_inputs: dict[str, Any], args: ActionArgs
) -> ActionRequest:
    return build_request(
        action=action,
        args=args,
        request_id=f"req-{uuid.uuid4().hex[:8]}",
        team=TeamContext(team_id=TEAM_ID, organization_id="org-1", region="us"),
        config=ResolvedConfig(source_type=source_type, job_inputs=job_inputs),
        deadline_seconds=ACTIONS[action].timeout_seconds,
    )


def dispatch_requests(requests: list[ActionRequest], *, allow_hosts: list[str]) -> list[ActionResponse]:
    outcomes = run_runner(
        {
            "mode": "requests",
            "requests": [encode_request(request).decode() for request in requests],
            "allow_hosts": allow_hosts,
        }
    )
    return [decode_response(outcome["response"].encode()) for outcome in outcomes]


@contextmanager
def local_postgres_database(*, password: str, replication: bool = False) -> Iterator[dict[str, Any]]:
    """A database and a login role in the Postgres server that the tests use, or a skip when there is none.

    `replication` gives the role the REPLICATION attribute, which creating a CDC slot needs. The server also
    gets the role `<user>_ro`, which can connect but has no other privilege, with the same password.
    """
    admin = settings.DATABASES["default"]
    host = admin.get("HOST") or "localhost"
    suffix = secrets.token_hex(4)
    name = role = f"gateway_e2e_{suffix}"
    readonly_role = f"{role}_ro"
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
        row = connection.execute("SHOW wal_level").fetchone()
        if replication and (row is None or row[0] != "logical"):
            pytest.skip("the Postgres server does not run with wal_level=logical")
        connection.execute(
            sql.SQL("CREATE ROLE {} LOGIN {} PASSWORD {}").format(
                sql.Identifier(role), sql.SQL("REPLICATION" if replication else ""), sql.Literal(password)
            )
        )
        connection.execute(
            sql.SQL("CREATE ROLE {} LOGIN PASSWORD {}").format(sql.Identifier(readonly_role), sql.Literal(password))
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
            connection.execute(sql.SQL("DROP ROLE IF EXISTS {}").format(sql.Identifier(readonly_role)))


def server_ssl_mode(database: dict[str, Any]) -> str:
    """`require` when the server has SSL on, else `disable`, so a test connects the way the server allows."""
    with psycopg.connect(
        host=database["host"],
        port=int(database["port"]),
        user=database["user"],
        password=database["password"],
        dbname=database["database"],
        sslmode="prefer",
        connect_timeout=5,
    ) as connection:
        row = connection.execute("SHOW ssl").fetchone()
    return "require" if row is not None and row[0] == "on" else "disable"
