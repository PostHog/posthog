import json
import datetime as dt

import pytest
from unittest.mock import Mock

import responses
from google.api_core.exceptions import Forbidden, ServiceUnavailable
from google.auth.credentials import AnonymousCredentials
from google.auth.exceptions import RefreshError
from google.cloud import bigquery

from products.warehouse_destinations.backend.core.table import TableReference
from products.warehouse_destinations.backend.destinations.bigquery.client import BigQueryClient
from products.warehouse_destinations.backend.destinations.bigquery.table import BigQueryTable
from products.warehouse_destinations.backend.facade.destinations.bigquery import (
    BigQueryBillingNotEnabled,
    BigQueryError,
    BigQueryForbidden,
    BigQueryImpersonationDenied,
    BigQueryNotFound,
    BigQueryPermissionDenied,
    DatasetReference,
)

API = "https://bigquery.googleapis.com/bigquery/v2/projects"
TABLES = f"{API}/target-project/datasets/ds/tables"
TARGET = TableReference("events", ("target-project", "ds"))


def open_client() -> BigQueryClient:
    return BigQueryClient(bigquery.Client(project="job-project", credentials=AnonymousCredentials()))


@pytest.mark.asyncio
@pytest.mark.parametrize("partitioned", [False, True])
async def test_get_or_create_and_manage_table(partitioned: bool) -> None:
    fields = [bigquery.SchemaField("id", "INTEGER", mode="REQUIRED")]
    if partitioned:
        fields.append(bigquery.SchemaField("timestamp", "TIMESTAMP"))
    remote = bigquery.Table(TARGET.fully_qualified_name, schema=fields)
    if partitioned:
        remote.time_partitioning = bigquery.TimePartitioning(
            type_="HOUR", field="timestamp", expiration_ms=86_400_000, require_partition_filter=True
        )
    remote.labels = {"owner": "warehouse"}
    remote.expires = dt.datetime(2035, 1, 1, tzinfo=dt.UTC)
    requested = BigQueryTable.from_bigquery_table(
        remote, primary_key=["id"], version_key=["timestamp"] if partitioned else []
    )
    body = remote.to_api_repr()
    if (native_partitioning := remote.time_partitioning) is not None:
        native_partitioning.field = "other"

    url = f"{TABLES}/events"
    with responses.RequestsMock() as google:
        google.get(url, status=404)
        google.post(TABLES, json=body, match=[responses.matchers.json_params_matcher(body)])
        google.get(url, json=body)
        google.delete(url, status=403)
        async with open_client() as client:
            created = await client.get_or_create_table(requested)
            assert created.expires == requested.expires
            assert created.primary_key == requested.primary_key
            assert created.version_key == requested.version_key
            assert created.time_partitioning == requested.time_partitioning
            assert created.labels == remote.labels

            with pytest.raises(RuntimeError, match="stop"):
                async with client.manage_table(requested, create=False) as existing:
                    assert existing.primary_key == requested.primary_key
                    assert existing.version_key == requested.version_key
                    assert existing["id"].mode == "REQUIRED"
                    raise RuntimeError("stop")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "table,requested,granted,expected",
    [
        (
            TARGET,
            ["bigquery.tables.getData", "bigquery.tables.updateData"],
            ["bigquery.tables.updateData", "bigquery.tables.getData"],
            True,
        ),
        (
            BigQueryTable("orders", (), TARGET.parents),
            ["bigquery.tables.getData", "bigquery.tables.updateData"],
            ["bigquery.tables.getData"],
            False,
        ),
        (TARGET, ["bigquery.tables.getData"], [], False),
        (TARGET, ["bigquery.tables.getData"], None, None),
    ],
    ids=["all-granted", "partially-granted", "no-grants", "request-forbidden"],
)
async def test_permissions_requires_all_requested_permissions(
    table: BigQueryTable | TableReference, requested: list[str], granted: list[str] | None, expected: bool | None
) -> None:
    with responses.RequestsMock() as google:
        google.post(
            f"{TABLES}/{table.name}:testIamPermissions",
            match=[responses.matchers.json_params_matcher({"permissions": requested})],
            status=403 if granted is None else 200,
            json={"permissions": granted} if granted else {},
        )
        async with open_client() as client:
            if granted is None:
                with pytest.raises(BigQueryForbidden):
                    await client.test_permissions(table, requested)
            else:
                assert await client.test_permissions(table, requested) is expected


@pytest.mark.asyncio
async def test_create_dataset_in_the_target_project() -> None:
    dataset = DatasetReference("ds", ("target-project",))
    body = {"datasetReference": {"projectId": "target-project", "datasetId": "ds"}}
    with responses.RequestsMock() as google:
        google.post(f"{API}/target-project/datasets", json=body)
        async with open_client() as client:
            await client.create_dataset(dataset)
        assert json.loads(google.calls[0].request.body)["datasetReference"] == body["datasetReference"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure,expected",
    [
        (RefreshError("iam.serviceAccounts.getAccessToken denied"), BigQueryImpersonationDenied),
        (ServiceUnavailable("auth plugin: iam.serviceAccounts.getAccessToken denied"), BigQueryImpersonationDenied),
        (Forbidden("User does not have bigquery.datasets.create permission"), BigQueryPermissionDenied),
        (Forbidden("Project cannot run DML; reason: billingNotEnabled"), BigQueryBillingNotEnabled),
    ],
)
async def test_dataset_errors_retain_the_reason_across_transports(
    failure: Exception, expected: type[BigQueryError]
) -> None:
    sdk = Mock(spec=bigquery.Client, project="proj")
    sdk.create_dataset.side_effect = failure
    async with BigQueryClient(sdk) as client:
        with pytest.raises(expected):
            await client.create_dataset(TableReference("ds", ("target",)))


@pytest.mark.asyncio
async def test_native_table_metadata_and_label_updates_preserve_other_labels() -> None:
    remote = bigquery.Table(
        TARGET.fully_qualified_name,
        schema=[
            bigquery.SchemaField(
                "details",
                "RECORD",
                mode="REPEATED",
                fields=[bigquery.SchemaField("amount", "BIGNUMERIC", precision=60, scale=12)],
            )
        ],
    )
    remote.labels = {"team": "data"}
    url = f"{TABLES}/events"
    with responses.RequestsMock() as google:
        google.get(url, status=404)
        google.get(url, status=403)
        google.get(url, status=404)
        google.get(url, json=remote.to_api_repr())
        google.patch(
            url,
            json=remote.to_api_repr(),
            match=[responses.matchers.json_params_matcher({"labels": {"team": "data", "owner": "warehouse"}})],
        )
        clone_ref = TableReference("clone", TARGET.parents)
        clone = bigquery.Table(clone_ref.fully_qualified_name, schema=remote.schema).to_api_repr()
        google.post(TABLES, json=clone, match=[responses.matchers.json_params_matcher(clone)])
        async with open_client() as client:
            with pytest.raises(BigQueryNotFound):
                await client.get_table(TARGET)
            with pytest.raises(BigQueryForbidden):
                await client.get_table_if_exists(TARGET)
            assert await client.get_table_if_exists(TARGET) is None
            table = await client.get_table_if_exists(TARGET)
            assert table is not None
            assert table.labels == {"team": "data"}
            details = table["details"]
            assert details.mode == "REPEATED"
            assert details.fields[0].bigquery_type.name == "BIGNUMERIC"
            assert details.to_destination_field().to_api_repr() == remote.schema[0].to_api_repr()
            await client.update_table_labels(table, {"owner": "warehouse"})

            await client.create_table(
                BigQueryTable(name=clone_ref.name, fields=table.fields, parents=clone_ref.parents), exists_ok=False
            )
