from concurrent.futures import Future
from datetime import date

import pytest

import dagster

from posthog.clickhouse.client.connection import NodeRole
from posthog.dags.common.clickhouse_s3_export import export_day_to_s3_parquet


class RecordingClient:
    def __init__(self) -> None:
        self.queries: list[tuple[str, dict]] = []

    def execute(self, query: str, settings: dict | None = None) -> list[tuple[str]]:
        self.queries.append((query, settings or {}))
        return [("aux-host-1",)]


class OneHostCluster:
    def __init__(self, role: NodeRole, client: RecordingClient) -> None:
        self.role = role
        self.client = client

    def any_host_by_role(self, fn, role: NodeRole) -> Future:
        assert role == self.role
        future: Future = Future()
        future.set_result(fn(self.client))
        return future


def _export(bucket: str, client: RecordingClient) -> str | None:
    return export_day_to_s3_parquet(
        dagster.build_op_context(),
        OneHostCluster(NodeRole.AUX, client),  # type: ignore[arg-type]
        node_role=NodeRole.AUX,
        bucket=bucket,
        prefix="table",
        day=date(2026, 12, 5),
        select="SELECT 1 AS one",
        query_settings={"max_threads": 4, "join_algorithm": "hash"},
    )


def test_export_overwrites_the_object_on_one_host() -> None:
    client = RecordingClient()

    assert _export("export-bucket", client) == "aux-host-1"
    query, settings = client.queries[-1]
    assert query == (
        "INSERT INTO FUNCTION s3('https://export-bucket.s3.amazonaws.com/table/day=2026-12-05/data.parquet', 'Parquet')\n"
        "SELECT 1 AS one"
    )
    assert {name: settings[name] for name in ("s3_truncate_on_insert", "max_threads", "join_algorithm")} == {
        "s3_truncate_on_insert": 1,
        "max_threads": 4,
        "join_algorithm": "hash",
    }


def test_export_without_a_bucket_runs_nothing() -> None:
    client = RecordingClient()

    assert _export("", client) is None
    assert client.queries == []


@pytest.mark.parametrize("bucket", ["bucket', 'Parquet') --", "Export-Bucket", "bucket/other"])
def test_export_refuses_a_bucket_that_could_change_the_statement(bucket: str) -> None:
    client = RecordingClient()

    with pytest.raises(ValueError):
        _export(bucket, client)
    assert client.queries == []
