import contextlib
import collections.abc
from typing import TypeVar

import pytest
from unittest import mock

import psycopg
from psycopg import sql

from posthog.psycopg_helpers import (
    BINARY_RESULT_ERROR,
    BinaryResultRefusedError,
    UserServerAsyncCursor,
    find_refused_result,
)
from posthog.test.test_psycopg_helpers import _FakeUserDatabaseServer

from products.batch_exports.backend.temporal.destinations.postgres_batch_export import PostgreSQLClient
from products.batch_exports.backend.temporal.destinations.redshift_batch_export import RedshiftClient

pytestmark = pytest.mark.asyncio

ClientT = TypeVar("ClientT", bound=PostgreSQLClient)


@contextlib.asynccontextmanager
async def _client_of_fake_server(
    client_class: type[ClientT],
    binary_column_format: int = 1,
    *,
    binary_query_prefix: bytes | None = None,
    error_query_prefix: bytes | None = None,
) -> collections.abc.AsyncIterator[ClientT]:
    server = _FakeUserDatabaseServer(
        binary_column_format, binary_query_prefix=binary_query_prefix, error_query_prefix=error_query_prefix
    )
    try:
        async with await psycopg.AsyncConnection.connect(
            host="127.0.0.1", port=server.port, sslmode="disable", cursor_factory=UserServerAsyncCursor
        ) as connection:
            client = client_class(
                user="test", password="test", host="127.0.0.1", port=server.port, database="test", ssl_mode="prefer"
            )
            client._connection = connection
            yield client
    finally:
        server.close()


async def _merge(client: PostgreSQLClient) -> None:
    await client.amerge_mutable_tables(
        final_table_name="final",
        stage_table_name="stage",
        schema="test",
        merge_key=("id",),
        update_key=("version",),
        update_when_matched=[("id", "BIGINT"), ("version", "BIGINT")],
    )


async def _insert(client: RedshiftClient) -> None:
    async with client.async_client_cursor() as cursor:
        await cursor.execute(sql.SQL("INSERT INTO example VALUES (%s)"), (1,))


async def _copy_from_s3(client: RedshiftClient) -> None:
    await client.acopy_from_s3_bucket(
        table_name="example",
        parquet_fields=["a"],
        schema_name="test",
        s3_bucket="example-bucket",
        manifest_key="manifest.json",
        authorization="arn:aws:iam::123456789012:role/example",
    )


async def _get_isolation_level(client: RedshiftClient) -> None:
    await client.aget_isolation_level()


@pytest.mark.parametrize(
    "client_class, server_options, operation",
    [
        pytest.param(PostgreSQLClient, {"binary_query_prefix": b"SET LOCAL"}, _merge, id="postgres_lock_timeout"),
        pytest.param(RedshiftClient, {}, _get_isolation_level, id="redshift_isolation_level"),
        pytest.param(RedshiftClient, {}, _insert, id="redshift_insert"),
        pytest.param(RedshiftClient, {}, _copy_from_s3, id="redshift_copy"),
    ],
)
async def test_a_refused_result_ends_the_operation(client_class, server_options, operation) -> None:
    async with _client_of_fake_server(client_class, **server_options) as client:
        with pytest.raises(BinaryResultRefusedError):
            await operation(client)


@contextlib.asynccontextmanager
async def _transaction_whose_rollback_fails(*_args, **_kwargs) -> collections.abc.AsyncIterator[None]:
    try:
        yield
    except Exception:
        raise psycopg.OperationalError("the rollback failed")


@pytest.mark.parametrize(
    "client_class, server_options, operation",
    [
        pytest.param(PostgreSQLClient, {"binary_query_prefix": b"SET LOCAL"}, _merge, id="postgres_lock_timeout"),
        pytest.param(RedshiftClient, {}, _get_isolation_level, id="redshift_isolation_level"),
    ],
)
async def test_a_failed_rollback_keeps_the_refusal(client_class, server_options, operation) -> None:
    async with _client_of_fake_server(client_class, **server_options) as client:
        with mock.patch.object(psycopg.AsyncConnection, "transaction", _transaction_whose_rollback_fails):
            with pytest.raises(Exception) as error:
                await operation(client)

    assert find_refused_result(error.value) is not None


async def test_a_failed_stage_table_cleanup_keeps_the_refusal() -> None:
    # Text results, so that the DROP fails with its own error and not with a refusal.
    async with _client_of_fake_server(PostgreSQLClient, binary_column_format=0, error_query_prefix=b"DROP") as client:
        with pytest.raises(BinaryResultRefusedError):
            async with client.managed_table("test", "stage", [("id", "BIGINT")], create=False):
                raise BinaryResultRefusedError(BINARY_RESULT_ERROR)
