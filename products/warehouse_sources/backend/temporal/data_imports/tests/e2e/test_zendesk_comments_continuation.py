import re
import json
import uuid
import threading
import contextlib
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest
from unittest import mock

from django.conf import settings
from django.test import override_settings

import requests
import temporalio.activity
from asgiref.sync import sync_to_async
from dlt.common.configuration.specs.aws_credentials import AwsCredentials
from temporalio.client import WorkflowFailureError
from temporalio.testing import WorkflowEnvironment

from posthog.hogql.query import execute_hogql_query

from posthog.temporal.utils import ExternalDataWorkflowInputs

from products.warehouse_sources.backend.models.external_data_schema import (
    FAILURE_STREAK_KEY,
    FAILURE_STREAK_LAST_FAILED_AT_KEY,
    FAILURE_STREAK_RUNS_KEY,
    SYNC_RUN_STALLED_MESSAGE,
    request_manual_runs,
)
from products.warehouse_sources.backend.temporal.data_imports.retry_limits import (
    FAILING_SCHEMA_MAX_IMPORT_ATTEMPTS,
    GIVE_UP_AFTER_FAILED_RUNS,
)
from products.warehouse_sources.backend.temporal.data_imports.tests.e2e.queue_replay import (
    ensure_queue_tables_in_test_database,
    patch_producer_to_test_database,
)
from products.warehouse_sources.backend.temporal.data_imports.tests.e2e.test_end_to_end import (
    BUCKET_NAME,
    DeltaMaintenance,
    ExternalDataJob,
    ExternalDataJobStatus,
    ExternalDataSchema,
    ExternalDataSchemaSyncType,
    ExternalDataSource,
    _create_worker,
    _execute_workflow,
    _get_test_database_url,
    _replay_v3_consumer,
)

ZENDESK = "https://test.zendesk.com"
TICKET_PAGES = [[1, 2], [3, 4], [5, 6]]
TICKET_IDS = [ticket for page in TICKET_PAGES for ticket in page]
COMMENTS_PER_TICKET = 2


def _comment_ids(ticket_id: int) -> list[int]:
    return [ticket_id * 100 + n for n in range(1, COMMENTS_PER_TICKET + 1)]


class FakeZendesk:
    def __init__(self) -> None:
        self.job = 0
        self.requests: list[tuple[int, str]] = []
        self.hang_on: dict[int, set[int]] = {}
        self._hung: set[tuple[int, int]] = set()
        self.dead_attempts: set[tuple[str | None, int]] = set()
        self.release = threading.Event()
        self.hung_count = 0

    def send(self, real_send: Any) -> Any:
        def send(session: requests.Session, request: requests.PreparedRequest, **kwargs: Any) -> requests.Response:
            url = request.url or ""
            if not url.startswith(ZENDESK):
                return real_send(session, request, **kwargs)
            body = self.comments(request) if "/comments" in url else self.tickets(request)
            response = requests.Response()
            response.status_code = 200
            response.url = url
            response.request = request
            response.headers["Content-Type"] = "application/json"
            response._content = json.dumps(body).encode()
            return response

        return send

    def tickets(self, request: Any) -> dict[str, Any]:
        self.requests.append((self.job, f"tickets?{urlsplit(request.url).query}"))
        after = parse_qs(urlsplit(request.url).query).get("page[after]", ["p0"])[0]
        index = int(after[1:])
        nxt = f"{ZENDESK}/api/v2/tickets?page%5Bsize%5D=100&page%5Bafter%5D=p{index + 1}"
        return {
            "tickets": [
                {"id": t, "updated_at": "2026-01-01T00:00:00Z", "created_at": "2026-01-01T00:00:00Z"}
                for t in TICKET_PAGES[index]
            ],
            "links": {"next": nxt if index + 1 < len(TICKET_PAGES) else None},
            "meta": {"has_more": index + 1 < len(TICKET_PAGES)},
        }

    def comments(self, request: Any) -> dict[str, Any]:
        match = re.search(r"/tickets/(\d+)/comments", request.url)
        assert match is not None
        ticket_id = int(match.group(1))
        self.requests.append((self.job, f"comments/{ticket_id}"))
        if ticket_id in self.hang_on.get(self.job, set()) and (self.job, ticket_id) not in self._hung:
            self._hung.add((self.job, ticket_id))
            info = temporalio.activity.info()
            self.dead_attempts.add((info.workflow_run_id, info.attempt))
            self.hung_count += 1
            self.release.wait()
            raise RuntimeError("zombie worker released at test teardown")
        return {
            "comments": [
                {"id": c, "created_at": f"2026-01-0{1 + (c % 5)}T00:00:00Z", "body": f"c{c}", "public": True}
                for c in _comment_ids(ticket_id)
            ],
            "links": {"next": None},
            "meta": {"has_more": False},
        }

    def comment_tickets_of(self, job: int) -> list[int]:
        return [int(path.split("/")[1]) for j, path in self.requests if j == job and path.startswith("comments/")]


@contextlib.contextmanager
def _dead_worker_heartbeats(fake: FakeZendesk) -> Iterator[None]:
    real = temporalio.activity.heartbeat

    def heartbeat(*details: Any) -> None:
        try:
            info = temporalio.activity.info()
        except RuntimeError:
            return real(*details)
        if (info.workflow_run_id, info.attempt) in fake.dead_attempts:
            return None
        return real(*details)

    with mock.patch.object(temporalio.activity, "heartbeat", heartbeat):
        yield


def _storage_settings() -> contextlib.ExitStack:
    def session_credentials(_self: Any) -> dict[str, Any]:
        return {
            "aws_access_key_id": settings.OBJECT_STORAGE_ACCESS_KEY_ID,
            "aws_secret_access_key": settings.OBJECT_STORAGE_SECRET_ACCESS_KEY,
            "endpoint_url": settings.OBJECT_STORAGE_ENDPOINT,
            "aws_session_token": None,
            "AWS_ALLOW_HTTP": "true",
            "AWS_S3_ALLOW_UNSAFE_RENAME": "true",
        }

    def object_store_credentials(_self: Any) -> dict[str, Any]:
        return {
            "aws_access_key_id": settings.OBJECT_STORAGE_ACCESS_KEY_ID,
            "aws_secret_access_key": settings.OBJECT_STORAGE_SECRET_ACCESS_KEY,
            "endpoint_url": settings.OBJECT_STORAGE_ENDPOINT,
            "region": "us-east-1",
            "AWS_ALLOW_HTTP": "true",
            "AWS_S3_ALLOW_UNSAFE_RENAME": "true",
        }

    stack = contextlib.ExitStack()
    stack.enter_context(
        override_settings(
            BUCKET_URL=f"s3://{BUCKET_NAME}",
            BUCKET_PATH=BUCKET_NAME,
            DATAWAREHOUSE_LOCAL_ACCESS_KEY=settings.OBJECT_STORAGE_ACCESS_KEY_ID,
            DATAWAREHOUSE_LOCAL_ACCESS_SECRET=settings.OBJECT_STORAGE_SECRET_ACCESS_KEY,
            DATAWAREHOUSE_LOCAL_BUCKET_REGION="us-east-1",
            DATAWAREHOUSE_BUCKET_DOMAIN="objectstorage:19000",
            DATA_WAREHOUSE_REDIS_HOST="localhost",
            DATA_WAREHOUSE_REDIS_PORT="6379",
            DATAWAREHOUSE_BUCKET=BUCKET_NAME,
        )
    )
    stack.enter_context(mock.patch.object(AwsCredentials, "to_session_credentials", session_credentials))
    stack.enter_context(mock.patch.object(AwsCredentials, "to_object_store_rs_credentials", object_store_credentials))
    stack.enter_context(
        mock.patch(
            "products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.pipeline.WAREHOUSE_SOURCES_DATABASE_URL",
            _get_test_database_url(),
        )
    )
    stack.enter_context(patch_producer_to_test_database())
    stack.enter_context(mock.patch.object(DeltaMaintenance, "run_scheduled"))
    stack.enter_context(mock.patch("products.warehouse_sources.backend.temporal.data_imports.metrics.get_producer"))
    stack.enter_context(
        mock.patch(
            "products.warehouse_sources.backend.temporal.data_imports.pipelines.core.batcher.DEFAULT_CHUNK_SIZE", 1
        )
    )
    return stack


async def _latest_job(team_id: int, schema_id: uuid.UUID) -> ExternalDataJob:
    job = await sync_to_async(
        ExternalDataJob.objects.filter(team_id=team_id, schema_id=schema_id).order_by("-created_at").first
    )()
    assert job is not None
    return job


@pytest.mark.usefixtures("_clean_sourcebatch_tables")
@pytest.mark.django_db(transaction=True)
@pytest.mark.asyncio
async def test_a_job_after_a_heartbeat_timeout_continues_the_ticket_comments_walk(team):
    fake = FakeZendesk()
    fake.hang_on = {1: {3, 5}}

    source = await sync_to_async(ExternalDataSource.objects.create)(
        source_id=uuid.uuid4(),
        connection_id=uuid.uuid4(),
        destination_id=uuid.uuid4(),
        team=team,
        status="running",
        source_type="Zendesk",
        job_inputs={"subdomain": "test", "api_key": "test_api_key", "email_address": "test@posthog.com"},
    )
    long_ago = (datetime.now(UTC) - timedelta(days=2)).isoformat()
    schema = await sync_to_async(ExternalDataSchema.objects.create)(
        name="ticket_comments",
        team_id=team.pk,
        source_id=source.pk,
        sync_type=ExternalDataSchemaSyncType.INCREMENTAL,
        sync_type_config={
            "incremental_field": "created_at",
            "incremental_field_type": "datetime",
            # A streak at the give-up threshold cuts each job to `FAILING_SCHEMA_MAX_IMPORT_ATTEMPTS`, so job 1
            # fails after that many hung attempts instead of the full import retry budget.
            FAILURE_STREAK_KEY: {
                FAILURE_STREAK_RUNS_KEY: GIVE_UP_AFTER_FAILED_RUNS,
                FAILURE_STREAK_LAST_FAILED_AT_KEY: long_ago,
            },
        },
    )

    def inputs() -> ExternalDataWorkflowInputs:
        return ExternalDataWorkflowInputs(
            team_id=team.pk, external_data_source_id=source.pk, external_data_schema_id=schema.id, billable=False
        )

    with (
        _storage_settings(),
        _dead_worker_heartbeats(fake),
        mock.patch.object(requests.Session, "send", fake.send(requests.Session.send)),
        ThreadPoolExecutor(max_workers=50) as executor,
    ):
        await sync_to_async(ensure_queue_tables_in_test_database)()
        try:
            async with await WorkflowEnvironment.start_time_skipping() as env:
                async with _create_worker(env, executor):
                    fake.job = 1
                    with pytest.raises(WorkflowFailureError):
                        await _execute_workflow(env, str(uuid.uuid4()), inputs())
                    job_1 = await _latest_job(team.pk, schema.id)
                    await _replay_v3_consumer(team_id=team.pk, schema_id=schema.id, job_id=str(job_1.id))

                    await sync_to_async(request_manual_runs)([schema.id], team.pk)
                    fake.job = 2
                    await _execute_workflow(env, str(uuid.uuid4()), inputs())
                    job_2 = await _latest_job(team.pk, schema.id)
                    await _replay_v3_consumer(team_id=team.pk, schema_id=schema.id, job_id=str(job_2.id))
                    fake.release.set()
        finally:
            fake.release.set()

    await sync_to_async(job_1.refresh_from_db)()
    await sync_to_async(job_2.refresh_from_db)()

    res = await sync_to_async(execute_hogql_query)("SELECT ticket_id, id FROM zendesk_ticket_comments", team)
    rows = sorted((int(t), int(c)) for t, c in res.results)

    assert fake.hung_count == FAILING_SCHEMA_MAX_IMPORT_ATTEMPTS
    assert job_1.status == ExternalDataJobStatus.FAILED
    assert job_1.latest_error == SYNC_RUN_STALLED_MESSAGE, job_1.latest_error

    assert not {1, 2} & set(fake.comment_tickets_of(2)), fake.comment_tickets_of(2)

    assert rows == sorted((t, c) for t in TICKET_IDS for c in _comment_ids(t))
    assert job_2.status == ExternalDataJobStatus.COMPLETED, job_2.latest_error
