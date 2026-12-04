import uuid
import functools
from collections.abc import Iterator

import pytest

from django.conf import settings

import boto3
import aioboto3
import pytest_asyncio
import botocore.exceptions
from botocore.config import Config

# The activity-log post_save signal lazily imports posthog.api.advanced_activity_logs
# (-> posthog.tasks.usage_report) the first time an ActivityLog row is created. In these
# temporal tests the worker logger has already reconfigured structlog to a WrapperLogger,
# under which usage_report's module-level logger.setLevel() raises AttributeError and crashes
# fixture setup. Importing the chain here — while structlog is still the default config —
# runs that module-level code safely and caches it, so the signal's lazy import is a no-op.
import posthog.api.advanced_activity_logs  # noqa: F401, E402 — warm import; see comment above
from posthog.sync import database_sync_to_async

# pytest finds fixtures in a conftest by name, so importing them is what registers them for this directory.
from posthog.temporal.tests.conftest import (  # noqa: F401
    _ignore_sigpipe,
    activity_environment,
    aorganization,
    ateam,
    auser,
    clickhouse_client,
    configure_logger_auto,
    organization,
    team,
    temporal_client,
)

from products.data_modeling.backend.facade.models import DAG, DataModelingJob, DataWarehouseSavedQuery, Node, NodeType

TEST_ROOT_BUCKET = "test-data-modeling"
SESSION = aioboto3.Session()
create_test_client = functools.partial(SESSION.client, endpoint_url=settings.OBJECT_STORAGE_ENDPOINT)


@pytest.fixture
def bucket_name(request) -> Iterator[str]:
    if hasattr(request, "param"):
        yield request.param
        return

    name = f"{TEST_ROOT_BUCKET}-{uuid.uuid4()}"
    yield name

    # Cleaned up here, not in minio_client: the materialize activity creates the bucket itself,
    # so tests that never ask for minio_client still leave one behind. Local object storage
    # reserves volumes per bucket and stops accepting writes once they run out.
    client = boto3.client(
        "s3",
        endpoint_url=settings.OBJECT_STORAGE_ENDPOINT,
        aws_access_key_id=settings.OBJECT_STORAGE_ACCESS_KEY_ID,
        aws_secret_access_key=settings.OBJECT_STORAGE_SECRET_ACCESS_KEY,
        config=Config(connect_timeout=2, read_timeout=10, retries={"max_attempts": 0}),
    )
    # Best effort: a test that never touched storage, or ran with storage down, must not fail here.
    try:
        client.head_bucket(Bucket=name)
        for page in client.get_paginator("list_objects_v2").paginate(Bucket=name):
            objects = page.get("Contents", [])
            if objects:
                client.delete_objects(Bucket=name, Delete={"Objects": [{"Key": obj["Key"]} for obj in objects]})
        client.delete_bucket(Bucket=name)
    except (botocore.exceptions.BotoCoreError, botocore.exceptions.ClientError):
        pass


@pytest_asyncio.fixture
async def minio_client(bucket_name):
    async with create_test_client(
        "s3",
        aws_access_key_id=settings.OBJECT_STORAGE_ACCESS_KEY_ID,
        aws_secret_access_key=settings.OBJECT_STORAGE_SECRET_ACCESS_KEY,
    ) as client:
        try:
            await client.head_bucket(Bucket=bucket_name)
        except Exception:
            await client.create_bucket(Bucket=bucket_name)

        yield client


@pytest_asyncio.fixture
async def asaved_query(ateam, auser):  # noqa: F811
    query = await database_sync_to_async(DataWarehouseSavedQuery.objects.create)(
        team=ateam,
        name="test_model",
        query={"query": "SELECT 1", "kind": "HogQLQuery"},
        created_by=auser,
    )
    yield query
    await database_sync_to_async(query.delete)()


@pytest_asyncio.fixture
async def adag(ateam):  # noqa: F811
    dag = await database_sync_to_async(DAG.objects.create)(team=ateam, name="test-dag")
    yield dag
    await database_sync_to_async(dag.delete)()


@pytest_asyncio.fixture
async def anode(ateam, asaved_query, adag):  # noqa: F811
    node = await database_sync_to_async(Node.objects.create)(
        team=ateam,
        saved_query=asaved_query,
        dag=adag,
        name="test_model",
        type=NodeType.MAT_VIEW,
    )
    yield node
    await database_sync_to_async(node.delete)()


@pytest_asyncio.fixture
async def ajob(ateam, asaved_query):  # noqa: F811
    job = await database_sync_to_async(DataModelingJob.objects.create)(
        team=ateam,
        saved_query=asaved_query,
        status=DataModelingJob.Status.RUNNING,
        workflow_id="test-workflow",
    )
    yield job
    await database_sync_to_async(job.delete)()
