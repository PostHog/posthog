import gc
import io
import re
import json
import weakref
import datetime as dt
from contextlib import nullcontext
from threading import get_ident
from urllib.parse import parse_qs, urlsplit

import pytest
from unittest.mock import AsyncMock, Mock, patch

import pyarrow as pa
import requests
import responses
import pyarrow.parquet as pq
from google.api_core.exceptions import (
    Forbidden,
    GatewayTimeout,
    InternalServerError,
    NotFound,
    RetryError,
    ServiceUnavailable,
    TooManyRequests,
)
from google.auth.credentials import AnonymousCredentials
from google.auth.exceptions import RefreshError, TransportError
from google.cloud import bigquery

from posthog.credentials_service.callers import CredentialsCaller
from posthog.integrations.testing import fake_integrations_backend

from products.warehouse_destinations.backend.core.table import TableReference
from products.warehouse_destinations.backend.destinations.bigquery.client import (
    BigQueryClient,
    BigQueryIncompatibleSchemaError,
)
from products.warehouse_destinations.backend.destinations.bigquery.jobs import StartQueryTimeoutError
from products.warehouse_destinations.backend.destinations.bigquery.table import BigQueryTable
from products.warehouse_destinations.backend.facade.api import open_bigquery_client
from products.warehouse_destinations.backend.facade.contracts import WriteDisposition
from products.warehouse_destinations.backend.facade.destinations.bigquery import (
    BigQueryBillingNotEnabled,
    BigQueryError,
    BigQueryForbidden,
    BigQueryImpersonationDenied,
    BigQueryLoadResult,
    BigQueryNotFound,
    BigQueryPermissionDenied,
    BigQueryUploadResult,
    DatasetReference,
)

API = "https://bigquery.googleapis.com/bigquery/v2/projects"
TABLES = f"{API}/target-project/datasets/ds/tables"
JOBS = f"{API}/job-project/jobs"
UPLOAD = "https://bigquery.googleapis.com/upload/bigquery/v2/projects/job-project/jobs"
SESSION = f"{UPLOAD}?upload_id=one"
TARGET = TableReference("events", ("target-project", "ds"))


def open_client() -> BigQueryClient:
    return BigQueryClient(bigquery.Client(project="job-project", credentials=AnonymousCredentials()))


def make_load_job_response(
    state: str, *, error: dict[str, str] | None = None, job_id: str = "load"
) -> dict[str, object]:
    return {
        "jobReference": {"projectId": "job-project", "location": "EU", "jobId": job_id},
        "configuration": {"load": {}},
        "status": {"state": state, **({"errorResult": error} if error else {})},
    }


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
@pytest.mark.parametrize(
    "states,clock,times_out",
    [
        (["PENDING", "PENDING", "RUNNING", "DONE"], [0, 1], False),
        (["PENDING", "PENDING"], [0, 60], True),
        (["PENDING", 503, "RUNNING", "DONE"], [0, 1], False),
        (["PENDING", 503], [0, 60], True),
        (["RUNNING", 429, "DONE"], [0], False),
        (["RUNNING", "DONE"], [0], False),
    ],
)
async def test_execute_query_pending_timeout(states: list[str | int], clock: list[int], times_out: bool) -> None:
    ref = {"projectId": "job-project", "jobId": "query-1"}
    resource = {"jobReference": ref, "configuration": {"query": {"query": "SELECT 1"}}}
    sdk = bigquery.Client(project="job-project", credentials=AnonymousCredentials())
    with (
        responses.RequestsMock() as google,
        patch.object(sdk, "close", wraps=sdk.close) as close,
        patch("asyncio.sleep", new_callable=AsyncMock) as sleep,
        patch("products.warehouse_destinations.backend.destinations.bigquery.jobs.monotonic", side_effect=clock),
    ):
        start = google.post(JOBS, json={**resource, "status": {"state": states[0]}})
        for state in states[1:]:
            if isinstance(state, int):
                google.get(
                    f"{JOBS}/query-1",
                    status=state,
                    headers={"Retry-After": "45"},
                    json={"error": {"message": "try again"}},
                )
            else:
                google.get(f"{JOBS}/query-1", json={**resource, "status": {"state": state}})
        if times_out:
            google.post(f"{JOBS}/query-1/cancel", status=403)
        else:
            google.get(f"{API}/job-project/queries/query-1", json={"jobReference": ref, "jobComplete": True})

        with pytest.raises(StartQueryTimeoutError, match="Query ID: query-1") if times_out else nullcontext():
            async with BigQueryClient(sdk) as client:
                await client.execute_query("SELECT 1", start_query_timeout=30, poll_interval=0)

        assert start.call_count == 1
        close.assert_called_once()
        if 429 in states:
            sleep.assert_awaited_with(45)


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["execute", "read", "read-page-denied", "read-result-unavailable"])
async def test_query_fetches_pages_off_loop_only_as_consumed(operation: str) -> None:
    event_loop_thread = get_ident()
    ref = {"projectId": "job-project", "jobId": "select", "location": "EU"}
    schema = {"fields": [{"name": "id", "type": "INTEGER"}]}
    results_url = f"{API}/job-project/queries/select"
    fetched: list[str] = []

    def get_results(request: requests.PreparedRequest) -> tuple[int, dict[str, str], str]:
        assert get_ident() != event_loop_thread
        params = parse_qs(urlsplit(str(request.url)).query)
        body = {"jobComplete": True, "jobReference": ref, "schema": schema, "totalRows": "3"}
        if params.get("maxResults") != ["0"]:
            token = params.get("pageToken", ["first"])[0]
            fetched.append(token)
            if token == "first":
                body.update(rows=[{"f": [{"v": "1"}]}, {"f": [{"v": "2"}]}], pageToken="next")
            elif operation == "read-page-denied":
                return (
                    403,
                    {},
                    json.dumps({"error": {"message": "access denied", "errors": [{"reason": "accessDenied"}]}}),
                )
            else:
                body.update(rows=[{"f": [{"v": "3"}]}])
        return 200, {}, json.dumps(body)

    with responses.RequestsMock() as google, patch("asyncio.sleep", new_callable=AsyncMock, side_effect=[None]):
        start = google.post(
            JOBS,
            json={"jobReference": ref, "configuration": {"query": {"query": "SELECT id"}}, "status": {"state": "DONE"}},
        )
        if operation == "read-result-unavailable":
            google.get(
                results_url,
                status=503,
                json={"error": {"message": "results unavailable", "errors": [{"reason": "jobBackendError"}]}},
            )
        google.add_callback(responses.GET, results_url, callback=get_results, content_type="application/json")
        async with open_client() as client:
            method = client.execute_query if operation == "execute" else client.read_query
            rows = await method("SELECT id", allow_replay=True)
            assert fetched == []
            if operation == "execute":
                assert rows is None
            else:
                assert rows is not None
                assert await anext(rows) == {"id": 1}
                assert await anext(rows) == {"id": 2}
                assert fetched == ["first"]
                if operation == "read-page-denied":
                    with pytest.raises(BigQueryPermissionDenied):
                        await anext(rows)
                else:
                    assert [row async for row in rows] == [{"id": 3}]
                assert fetched == ["first", "next"]
        assert start.call_count == 1


@pytest.mark.asyncio
async def test_read_query_without_a_result_set_finishes_without_requesting_a_page() -> None:
    ref = {"projectId": "job-project", "jobId": "ddl"}
    with responses.RequestsMock() as google:
        google.post(JOBS, json={"jobReference": ref, "configuration": {"query": {}}, "status": {"state": "DONE"}})
        google.get(f"{API}/job-project/queries/ddl", json={"jobReference": ref, "jobComplete": True})
        async with open_client() as client:
            rows = await client.read_query("CREATE TABLE ds.example (id INT64)")
            assert [row async for row in rows] == []


@pytest.mark.asyncio
@pytest.mark.parametrize("read", [True, False], ids=["read", "execute"])
@pytest.mark.parametrize(
    "reason,allow_replay,replayed",
    [("invalidQuery", True, False), ("backendError", False, False), ("backendError", True, True)],
)
async def test_query_replays_only_when_allowed_and_job_failure_is_retryable(
    read: bool, reason: str, allow_replay: bool, replayed: bool
) -> None:
    ref = {"projectId": "job-project", "jobId": "bad-query"}
    replacement = {**ref, "jobId": "replacement"}
    with responses.RequestsMock() as google, patch("asyncio.sleep", new_callable=AsyncMock, side_effect=[None]):
        google.post(
            JOBS,
            json={
                "jobReference": ref,
                "configuration": {"query": {"query": "SELECT missing"}},
                "status": {"state": "RUNNING"},
            },
        )
        google.get(
            f"{JOBS}/bad-query",
            json={
                "jobReference": ref,
                "configuration": {"query": {"query": "SELECT missing"}},
                "status": {"state": "DONE", "errorResult": {"reason": reason, "message": "query failed"}},
            },
        )
        if replayed:
            google.post(
                JOBS, json={"jobReference": replacement, "configuration": {"query": {}}, "status": {"state": "DONE"}}
            )
            google.get(
                f"{API}/job-project/queries/replacement", json={"jobReference": replacement, "jobComplete": True}
            )

        async with open_client() as client:
            method = client.read_query if read else client.execute_query
            with nullcontext() if replayed else pytest.raises(BigQueryError, match="query failed"):
                if allow_replay:
                    await method("SELECT missing", allow_replay=True)
                else:
                    await method("SELECT missing")

        ids = [
            json.loads(call.request.body)["jobReference"]["jobId"]
            for call in google.calls
            if call.request.method == "POST"
        ]
        assert len(ids) == len(set(ids)) == (2 if replayed else 1)


@pytest.mark.asyncio
async def test_parquet_load_uses_each_targets_schema_and_releases_the_file_without_gc() -> None:
    data = pa.table({"names": [["a", "b"], ["c"]]})
    typed = BigQueryTable.from_bigquery_table(
        bigquery.Table(TARGET.fully_qualified_name, schema=[bigquery.SchemaField("names", "STRING", mode="REPEATED")])
    )
    inferred = TableReference("another", TARGET.parents)
    loads: tuple[tuple[BigQueryTable | TableReference, bool, int, WriteDisposition, str], ...] = (
        (typed, False, 1, "append", "WRITE_APPEND"),
        (typed, True, 1, "append", "WRITE_APPEND"),
        (inferred, False, 3, "append", "WRITE_APPEND"),
        (inferred, False, 1, "overwrite", "WRITE_TRUNCATE"),
    )
    with responses.RequestsMock() as google:
        google.post(UPLOAD, headers={"Location": SESSION})
        google.get(f"{TABLES}/events", json=bigquery.Table(TARGET.fully_qualified_name).to_api_repr())
        google.get(f"{TABLES}/another", json=bigquery.Table(inferred.fully_qualified_name).to_api_repr())
        async with open_client() as client:
            for table, infer_schema, reloads, disposition, expected_disposition in loads:
                first_call = len(google.calls)
                google.put(SESSION, json=make_load_job_response("RUNNING", job_id=table.name))
                for state in ["RUNNING"] * (reloads - 1) + ["DONE"]:
                    google.get(f"{JOBS}/{table.name}", json=make_load_job_response(state, job_id=table.name))
                file = io.BytesIO()
                pq.write_table(data, file)
                file_ref = weakref.ref(file)
                was_enabled = gc.isenabled()
                gc.disable()
                try:
                    job = await client.load_file(
                        file,
                        format="Parquet",
                        table=table,
                        poll_interval=0,
                        write_disposition=disposition,
                        infer_schema=infer_schema,
                    )
                    del file
                    assert file_ref() is None
                finally:
                    if was_enabled:
                        gc.enable()
                assert job.job_id == table.name
                upload, contents = (c.request for c in list(google.calls)[first_call:] if c.request.method != "GET")
                assert pq.read_table(io.BytesIO(contents.body)).equals(data)
                config = json.loads(upload.body)["configuration"]["load"]
                assert config["destinationTable"] == {
                    "projectId": "target-project",
                    "datasetId": "ds",
                    "tableId": table.name,
                }
                assert config["sourceFormat"] == "PARQUET" and config["writeDisposition"] == expected_disposition
                assert config["createDisposition"] == "CREATE_NEVER"
                if table is typed and not infer_schema:
                    assert config["schema"]["fields"] == [{"name": "names", "type": "STRING", "mode": "REPEATED"}]
                    assert config["parquetOptions"]["enableListInference"] is True
                    assert "autodetect" not in config
                else:
                    assert "schema" not in config
                    assert config["autodetect"] is True
                    assert config["decimalTargetTypes"] == ["NUMERIC", "BIGNUMERIC"]
                    if disposition == "append":
                        assert config["schemaUpdateOptions"] == ["ALLOW_FIELD_ADDITION"]
                    else:
                        assert "schemaUpdateOptions" not in config


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "polls,error",
    [
        ([ServiceUnavailable("unavailable"), False, True], None),
        ([GatewayTimeout("timeout"), TooManyRequests("slow down"), True], None),
        ([RetryError("deadline", cause=InternalServerError("internal")), True], None),
        ([requests.exceptions.ConnectionError("reset"), requests.exceptions.Timeout("timeout"), True], None),
        ([TransportError("token refresh"), True], None),
        ([Forbidden("quota", errors=[{"reason": "quotaExceeded"}]), True], None),
        ([NotFound("job not found")], BigQueryNotFound),
        ([False, Forbidden("forbidden")], BigQueryForbidden),
    ],
)
async def test_load_file_retries_transient_poll_errors_without_uploading_again(
    polls: list[Exception | bool], error: type[Exception] | None
) -> None:
    sdk = Mock(spec=bigquery.Client, project="job-project")
    job = sdk.load_table_from_file.return_value
    job.job_id = "load"
    job.output_rows = 5
    job.exception.return_value = None
    job.done.side_effect = polls
    target = BigQueryTable(TARGET.name, (), TARGET.parents, location="EU")
    with patch("asyncio.sleep", new_callable=AsyncMock):
        async with BigQueryClient(sdk) as client:
            with pytest.raises(error) if error else nullcontext():
                assert await client.load_file(io.BytesIO(b"x"), "Parquet", target) == BigQueryLoadResult(
                    job_id="load", output_rows=5
                )
    sdk.load_table_from_file.assert_called_once()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "reason,message,error",
    [
        ("backendError", "temporary", None),
        ("quotaExceeded", "daily load quota", None),
        ("invalid", "matched no files", None),
        ("invalidQuery", "Required field user_id cannot be null", BigQueryIncompatibleSchemaError),
        ("notFound", "Table no longer exists", BigQueryNotFound),
        ("accessDenied", "access denied", BigQueryPermissionDenied),
        ("invalid", "invalid parquet", BigQueryError),
    ],
)
async def test_terminal_load_failure_retries_only_recoverable_jobs(
    reason: str, message: str, error: type[Exception] | None
) -> None:
    with responses.RequestsMock() as google, patch("asyncio.sleep", new_callable=AsyncMock):
        google.get(f"{TABLES}/events", json=bigquery.Table(TARGET.fully_qualified_name).to_api_repr())
        start = google.post(UPLOAD, headers={"Location": SESSION})
        google.put(SESSION, json=make_load_job_response("DONE", error={"reason": reason, "message": message}))
        if error is None:
            google.put(SESSION, json=make_load_job_response("DONE", job_id="replacement"))
        async with open_client() as client:
            with (
                pytest.raises(error, match="user_id" if error is BigQueryIncompatibleSchemaError else message)
                if error
                else nullcontext()
            ):
                job = await client.load_file(io.BytesIO(b"payload"), "Parquet", TARGET)
                assert job.job_id == "replacement"
        assert start.call_count == (1 if error else 2)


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


@pytest.mark.asyncio
async def test_table_operations_submit_google_sql_for_the_supplied_tables_and_fields() -> None:
    source = TableReference("stage", TARGET.parents)
    target = BigQueryTable.from_bigquery_table(
        bigquery.Table(
            TARGET.fully_qualified_name,
            schema=[bigquery.SchemaField("price", "INTEGER"), bigquery.SchemaField("id", "INTEGER")],
        )
    )
    addition = BigQueryTable.from_bigquery_table(
        bigquery.Table(
            source.fully_qualified_name,
            schema=[
                bigquery.SchemaField("tax amount", "NUMERIC", precision=18, scale=2),
                bigquery.SchemaField("rate", "FLOAT"),
            ],
        )
    )
    sql: list[dict] = []

    def submit(request: requests.PreparedRequest) -> tuple[int, dict[str, str], str]:
        assert request.body is not None
        body = json.loads(request.body)
        sql.append(body["configuration"]["query"])
        return 200, {}, json.dumps({**body, "status": {"state": "DONE"}})

    with responses.RequestsMock() as google:
        google.get(f"{TABLES}/events", json=bigquery.Table(TARGET.fully_qualified_name).to_api_repr())
        google.add_callback(responses.POST, JOBS, callback=submit, content_type="application/json")
        google.get(re.compile(rf"{API}/job-project/queries/"), json={"jobComplete": True})
        async with open_client() as client:
            await client.add_columns(TARGET, ())
            await client.add_columns(TARGET, addition.fields)
            await client.drop_column(target, "old name")
            await client.delete_rows(target, column="chunk index", value=37)
            await client.prepare_load(target, pa.table({"price": [1.5]}), allow_widening=True)
            await client.merge_tables(
                target, source, columns=["id", "account", "tax amount"], primary_keys=["account", "id"]
            )
            await client.merge_tables(target, source, columns=["id"], primary_keys=["id"])

    assert [query["query"] for query in sql] == [
        "ALTER TABLE `target-project.ds.events` ADD COLUMN IF NOT EXISTS `tax amount` NUMERIC(18, 2), ADD COLUMN IF NOT EXISTS `rate` FLOAT64",
        "ALTER TABLE `target-project.ds.events` DROP COLUMN IF EXISTS `old name`",
        "DELETE FROM `target-project.ds.events` WHERE `chunk index` = @value",
        "ALTER TABLE `target-project.ds.events` ALTER COLUMN `price` SET DATA TYPE FLOAT64",
        "MERGE `target-project.ds.events` T USING `target-project.ds.stage` S ON T.`account` = S.`account` AND T.`id` = S.`id` "
        "WHEN MATCHED THEN UPDATE SET T.`tax amount` = S.`tax amount` "
        "WHEN NOT MATCHED THEN INSERT (`id`, `account`, `tax amount`) VALUES (S.`id`, S.`account`, S.`tax amount`)",
        "MERGE `target-project.ds.events` T USING `target-project.ds.stage` S ON T.`id` = S.`id` "
        "WHEN NOT MATCHED THEN INSERT (`id`) VALUES (S.`id`)",
    ]
    assert sql[2]["queryParameters"] == [
        {"name": "value", "parameterType": {"type": "INT64"}, "parameterValue": {"value": "37"}}
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("output_rows,expected_rows", [(0, 0), (None, 2)])
async def test_load_arrow_reports_the_delivered_rows_and_the_encoded_upload_size(
    output_rows: int | None, expected_rows: int
) -> None:
    data = pa.table({"value": ["one", "two"]})
    job = make_load_job_response("DONE")
    if output_rows is not None:
        job["statistics"] = {"load": {"outputRows": str(output_rows)}}

    with responses.RequestsMock() as google:
        google.get(f"{TABLES}/events", json=bigquery.Table(TARGET.fully_qualified_name).to_api_repr())
        google.post(UPLOAD, headers={"Location": SESSION})
        google.put(SESSION, json=job)
        async with open_client() as client:
            result = await client.load_arrow(data, TARGET, write_disposition="overwrite")

        payload = google.calls[2].request.body
        assert pq.read_table(io.BytesIO(payload)).equals(data)
        assert json.loads(google.calls[1].request.body)["configuration"]["load"]["writeDisposition"] == "WRITE_TRUNCATE"
        assert result == BigQueryUploadResult(rows_loaded=expected_rows, bytes_uploaded=len(payload))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "reason,replayed,disposition,expected_disposition",
    [("invalid", False, "append", "WRITE_APPEND"), ("backendError", True, "overwrite", "WRITE_TRUNCATE")],
)
async def test_copy_replays_only_retryable_job_failures(
    reason: str, replayed: bool, disposition: WriteDisposition, expected_disposition: str
) -> None:
    ref = {"projectId": "job-project", "jobId": "copy", "location": "EU"}
    with responses.RequestsMock() as google, patch("asyncio.sleep", new_callable=AsyncMock):
        google.post(JOBS, json={"jobReference": ref, "configuration": {"copy": {}}, "status": {"state": "RUNNING"}})
        google.get(
            f"{JOBS}/copy",
            json={
                "jobReference": ref,
                "configuration": {"copy": {}},
                "status": {"state": "DONE", "errorResult": {"reason": reason, "message": "copy failed"}},
            },
        )
        if replayed:
            google.post(
                JOBS,
                json={
                    "jobReference": {**ref, "jobId": "next"},
                    "configuration": {"copy": {}},
                    "status": {"state": "DONE"},
                },
            )

        async with open_client() as client:
            with nullcontext() if replayed else pytest.raises(BigQueryError, match="copy failed"):
                await client.copy_table(
                    BigQueryTable("stage", (), TARGET.parents, location="EU"), TARGET, write_disposition=disposition
                )
        config = json.loads(google.calls[0].request.body)["configuration"]["copy"]
        assert config["writeDisposition"] == expected_disposition
        assert config["sourceTables"][0]["tableId"] == "stage"
        assert config["destinationTable"]["tableId"] == "events"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "operation,outcome",
    [
        ("copy", "lost-response"),
        ("copy", "not-accepted"),
        ("copy", "duplicate"),
        ("query", "lost-response"),
        ("load", "lost-response"),
        ("load", "duplicate"),
    ],
)
async def test_ambiguous_submission_resumes_or_resubmits_the_same_job(operation: str, outcome: str) -> None:
    submitted: list[str] = []
    looked_up: list[str] = []
    config = {operation: {"query": "DELETE FROM ds.events WHERE id = 1"} if operation == "query" else {}}
    resource = {"configuration": config, "status": {"state": "DONE"}}
    if operation == "load":
        resource["statistics"] = {"load": {"outputRows": "5"}}

    def submit(request: requests.PreparedRequest) -> tuple[int, dict[str, str], str]:
        assert request.body is not None
        ref = json.loads(request.body)["jobReference"]
        assert ref["location"] == "europe-west1"
        submitted.append(ref["jobId"])
        if outcome == "duplicate":
            return 409, {}, json.dumps({"error": {"message": "already exists"}})
        if operation == "load":
            return 200, {"Location": SESSION}, ""
        if len(submitted) == 1:
            raise requests.Timeout("lost submission response")
        return 200, {}, json.dumps({**resource, "jobReference": ref})

    def look_up_job(request: requests.PreparedRequest) -> tuple[int, dict[str, str], str]:
        url = urlsplit(str(request.url))
        assert parse_qs(url.query)["location"] == ["europe-west1"]
        job_id = url.path.rsplit("/", 1)[-1]
        looked_up.append(job_id)
        if outcome == "not-accepted":
            return 404, {}, json.dumps({"error": {"message": "not found"}})
        ref = {"projectId": "job-project", "jobId": job_id, "location": "europe-west1"}
        return 200, {}, json.dumps({**resource, "jobReference": ref})

    with (
        fake_integrations_backend() as integrations,
        patch(
            "google.oauth2.service_account.Credentials.from_service_account_info", return_value=AnonymousCredentials()
        ),
        responses.RequestsMock() as google,
        patch("asyncio.sleep", new_callable=AsyncMock, side_effect=[None]),
    ):
        integration = integrations.seed(
            team_id=1,
            kind="google-cloud-service-account",
            external_id="warehouse@example.com",
            config={"project_id": "job-project", "service_account_email": "warehouse@example.com"},
            sensitive_config={
                "private_key": "test-key",
                "private_key_id": "test",
                "token_uri": "https://oauth2.googleapis.com/token",
            },
        )
        google.get(
            f"{TABLES}/events",
            json={**bigquery.Table(TARGET.fully_qualified_name).to_api_repr(), "location": "europe-west1"},
        )
        google.add_callback(
            responses.POST, UPLOAD if operation == "load" else JOBS, callback=submit, content_type="application/json"
        )
        google.add_callback(
            responses.GET, re.compile(rf"{JOBS}/[^?]+"), callback=look_up_job, content_type="application/json"
        )
        if operation == "query":
            google.get(re.compile(rf"{API}/job-project/queries/"), json={"jobComplete": True})
        elif operation == "load" and outcome == "lost-response":
            google.put(SESSION, body=TimeoutError("lost upload response"))

        async with open_bigquery_client(
            team_id=1, integration_id=integration.id, caller=CredentialsCaller.WAREHOUSE_SOURCES
        ) as client:
            table = await client.get_table(TARGET)
            if operation == "query":
                await client.delete_rows(table, column="id", value=1)
            elif operation == "load":
                result = await client.load_file(io.BytesIO(b"payload"), "Parquet", table)
                assert result == BigQueryLoadResult(job_id=submitted[0], output_rows=5)
            else:
                await client.copy_table(table, TableReference("copy", TARGET.parents), write_disposition="append")

    assert looked_up == [submitted[0]]
    assert submitted == [submitted[0]] * (2 if outcome == "not-accepted" else 1)
