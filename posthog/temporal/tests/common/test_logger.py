import io
import json
import uuid
import random
import typing
import asyncio
import datetime as dt
import operator
import dataclasses
from typing import cast

import pytest
import time_machine
from unittest.mock import patch

from django.conf import settings
from django.test import override_settings

import structlog
import pytest_asyncio
import temporalio.testing
import temporalio.activity
import temporalio.workflow
from opentelemetry.sdk._logs import LoggerProvider
from opentelemetry.sdk._logs.export import InMemoryLogExporter, SimpleLogRecordProcessor
from opentelemetry.sdk.resources import Resource
from temporalio.common import RetryPolicy
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import UnsandboxedWorkflowRunner, Worker

from posthog.clickhouse.client import sync_execute
from posthog.clickhouse.log_entries import (
    KAFKA_LOG_ENTRIES_TABLE_SQL,
    LOG_ENTRIES_TABLE,
    LOG_ENTRIES_TABLE_MV_SQL,
    TRUNCATE_LOG_ENTRIES_TABLE_SQL,
)
from posthog.kafka_client.client import _AsyncKafkaProducer
from posthog.kafka_client.topics import KAFKA_LOG_ENTRIES
from posthog.otel_logs import otel_log_mirror_processor, reset_otel_logs_for_tests
from posthog.temporal.common.logger import BACKGROUND_LOGGER_TASKS, Logger, configure_logger, resolve_log_source

pytestmark = pytest.mark.asyncio


class LogCapture:
    """A test StructLog processor to capture logs."""

    def __init__(self, drop: bool = True):
        self.write_entries: list[str] = []
        self.produce_entries: list[str] = []
        self.drop = drop

    def __call__(self, logger, method_name, messages):
        """Append event_dict to entries and optionally drop the log."""
        if message := messages.get("write_message", None):
            self.write_entries.append(message)
        if message := messages.get("produce_message", None):
            self.produce_entries.append(message)

        if self.drop:
            raise structlog.DropEvent()
        else:
            return messages


@pytest.fixture()
def log_capture(request):
    """Return a LogCapture processor for inspection in tests."""
    try:
        drop = request.param
    except AttributeError:
        drop = True

    return LogCapture(drop)


class QueueCapture(asyncio.Queue[bytes]):
    """A test asyncio.Queue that captures items that we put into it."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.entries = []

    def put_nowait(self, item):
        """Append item to entries and delegate to asyncio.Queue."""
        self.entries.append(item)
        super().put_nowait(item)


@pytest_asyncio.fixture()
async def queue():
    """Return a QueueCapture queue for inspection in tests."""
    queue = QueueCapture(maxsize=0)

    yield queue


class CaptureKafkaProducer:
    """Wrap a `_AsyncKafkaProducer` to captures calls to `produce`."""

    def __init__(self, *args, topic: str, producer: _AsyncKafkaProducer, **kwargs):
        self.entries: list[dict[str, str | bytes]] = []
        self.producer: _AsyncKafkaProducer = producer
        self._is_closed = False

    async def produce(self, *, topic, data, key=None, value_serializer=None):
        """Append an entry and delegate to `_AsyncKafkaProducer`."""
        if value_serializer is not None:
            data = value_serializer(data)

        self.entries.append(
            {
                "topic": topic,
                "value": data,
                "key": key,
            }
        )
        return await self.producer.produce(topic, data, key, value_serializer=lambda v: v)

    async def flush(self, timeout=None):
        await self.producer.flush()

    async def close(self):
        if self._is_closed:
            return

        await self.producer.close()
        self._is_closed = True

    @property
    def _closed(self):
        return self._is_closed


@pytest_asyncio.fixture(scope="function")
async def producer():
    """Yield a CaptureKafkaProducer to inspect entries captured.

    After usage, we ensure the producer was closed to avoid leaking/warnings.
    """
    from posthog.kafka_client.routing import new_async_producer

    kafka_producer = await new_async_producer(topic=KAFKA_LOG_ENTRIES)
    producer = CaptureKafkaProducer(
        topic=KAFKA_LOG_ENTRIES, bootstrap_servers=settings.KAFKA_PROFILES["default"].hosts, producer=kafka_producer
    )

    yield producer

    if producer._closed is False:
        await producer.close()


@pytest_asyncio.fixture(autouse=True, scope="function")
async def configure_logger_auto(log_capture, queue, producer):
    """Configure StructLog logging for testing.

    The extra parameters configured for testing are:
    * Add a LogCapture processor to capture logs.
    * Set the queue and producer to capture messages sent.
    * Do not cache logger to ensure each test starts clean.

    This fixture shadows the `configure_logger_auto` fixture so
    that we override the usual configuration with the specific parameters
    we need in these tests.
    """
    loop = asyncio.get_running_loop()
    with override_settings(TEST=False, DEBUG=False):
        configure_logger(
            extra_processors=[log_capture],
            queue=queue,
            producer=producer,
            cache_logger_on_first_use=False,
            loop=loop,
            raise_on_producer_error=True,
        )

    yield

    for task in BACKGROUND_LOGGER_TASKS.values():
        # Clean up logger tasks to avoid leaking/warnings.
        task.cancel()

    await asyncio.wait(BACKGROUND_LOGGER_TASKS.values())


@pytest.fixture(autouse=True, scope="function")
def structlog_context():
    """Ensure a clean structlog context for tests."""
    ctx = structlog.contextvars.get_contextvars()
    structlog.contextvars.clear_contextvars()

    yield

    structlog.contextvars.clear_contextvars()
    structlog.contextvars.bind_contextvars(**ctx)


async def test_logger_context(log_capture):
    """Test whether log messages contain the expected context.

    We expect a log message to contain:
    * The actual log message.
    * The log name passed to `get_logger`.
    * Context from global context (set by `bind_contextvars`).
    * Context from bound logger (set by `bind` method).
    * Keyword arguments passed to log method.
    * Additional context set by processors:
      * Log level.
      * Callsite parameters.
      * Timestamp
    * All of the above in both the sync and async versions of log method.

    We do **NOT** check for Temporal context in this test.
    """
    context_uuid = uuid.uuid4()
    structlog.contextvars.bind_contextvars(team_id=1, destination="Somewhere", uuid=context_uuid)
    logger = structlog.get_logger("test_logger_context")
    bound = logger.bind(test=True)

    bound.info("Hi! This is an %s log", "info", another=False)
    await bound.ainfo("Hi! This is an %s log", "info", another=False)

    assert len(log_capture.write_entries) == 2
    assert len(log_capture.produce_entries) == 0

    for entry in log_capture.write_entries:
        info_dict = json.loads(entry)

        assert info_dict.pop("msg") == "Hi! This is an info log"
        assert info_dict.pop("logger") == "test_logger_context"
        assert info_dict.pop("test") is True
        assert info_dict.pop("another") is False
        assert info_dict.pop("team_id") == 1
        assert info_dict.pop("destination") == "Somewhere"
        assert info_dict.pop("level") == "info"
        # Not deterministic, we just check it's there.
        assert info_dict.pop("timestamp") is not None
        assert info_dict.pop("func_name") == "test_logger_context"
        assert info_dict.pop("filename") == "test_logger.py"
        # Could change if test file changes, so we just check it's there.
        assert info_dict.pop("lineno") is not None
        assert info_dict.pop("uuid") == str(context_uuid)
        assert not info_dict


async def test_logger_renders_tracebacks(log_capture):
    """Test whether log messages contain tracebacks rendered properly.

    We check all possible ways of capturing exceptions in a log call:
    * Passing the exception object: `exc_info=e`.
    * Passing `True`: `exc_info=True`.
    * Using the `exception` log method.
    * Async versions of all of the above.
    """
    logger = structlog.get_logger("test_logger_renders_tracebacks")

    try:
        raise ValueError("Oh no!")
    except Exception as e:
        logger.error("Error", exc_info=e)  # noqa: TRY400
        logger.error("Error", exc_info=True)
        logger.exception("Error")

        await logger.aerror("Error", exc_info=e)
        await logger.aerror("Error", exc_info=True)
        await logger.aexception("Error")

    assert len(log_capture.write_entries) == 6
    assert len(log_capture.produce_entries) == 0

    for entry in log_capture.write_entries:
        entry_dict = json.loads(entry)

        assert "exc_info" not in entry_dict
        assert entry_dict["exception.type"] == "ValueError"
        assert entry_dict["exception.message"] == "Oh no!"
        assert entry_dict["exception.stacktrace"].startswith("Traceback (most recent call last):\n")
        assert 'raise ValueError("Oh no!")' in entry_dict["exception.stacktrace"]


async def test_logger_formats_positional_args(log_capture):
    """Test whether positional arguments are formatted in the message."""
    logger = structlog.get_logger("test_logger_formats_positional_args")

    logger.info("Hi! This is an %s log with %s %s", "info", "positional", "arguments")
    logger.error(
        "Hi! This is an %(level)s log with %(contains)s", {"level": "error", "contains": "named positional arguments"}
    )

    assert len(log_capture.write_entries) == 2

    info_entry, error_entry = log_capture.write_entries
    info_dict, error_dict = json.loads(info_entry), json.loads(error_entry)
    assert info_dict["msg"] == "Hi! This is an info log with positional arguments"
    assert error_dict["msg"] == "Hi! This is an error log with named positional arguments"


async def test_logger_scrubs_credential_urls(log_capture: LogCapture) -> None:
    logger = structlog.get_logger("test_logger_scrubs_credential_urls")
    url = "https://user:pw@example.com/a?api_key=abc"
    scrubbed = "https://example.com/a?api_key=[REDACTED]"

    routing = {
        "team_id": 1,
        "workflow_type": "external-data-job",
        "workflow_id": "00000000-0000-0000-0000-000000000000-2026-12-01T00:00:00",
        "workflow_run_id": "sk-ant-fake-run",
    }

    with structlog.contextvars.bound_contextvars(**routing):
        try:
            raise ValueError(f"404 for url: {url}")
        except ValueError as error:
            logger.exception(
                "Fetching %s",
                url,
                request={"url": url, "headers": {"Authorization": "Bearer zyxwvutsrqponmlkjihgfedcba"}},
                error=error,
                resource_name=url,
                password="fake-password-value",
            )

    (entry,) = log_capture.write_entries
    entry_dict = json.loads(entry)
    assert entry_dict["msg"] == f"Fetching {scrubbed}"
    assert entry_dict["request"] == {"url": scrubbed, "headers": {"Authorization": "[REDACTED]"}}
    assert entry_dict["password"] == "[REDACTED]"
    assert entry_dict["error"] == f"404 for url: {scrubbed}"
    assert entry_dict["exception.message"] == f"404 for url: {scrubbed}"
    (produced_message,) = log_capture.produce_entries
    produced = cast(bytes, produced_message).decode()
    assert scrubbed in json.loads(produced)["message"]
    assert json.loads(produced)["instance_id"] == "sk-ant-fake-run"
    assert "api_key=abc" not in produced
    assert "user:pw" not in produced


def test_logger_scrubs_before_the_otel_mirror_and_on_the_console() -> None:
    reset_otel_logs_for_tests()
    exporter = InMemoryLogExporter()
    provider = LoggerProvider(resource=Resource.create({"service.name": "scrub-test"}))
    provider.add_log_record_processor(SimpleLogRecordProcessor(exporter))
    console = io.StringIO()
    with patch("posthog.otel_logs._build_provider", return_value=provider), override_settings(TEST=True):
        mirror = otel_log_mirror_processor("scrub-test", logger_prefix="", attribute_allowlist={"url", "error"})
        configure_logger(otel_log_mirror=mirror, file=console, cache_logger_on_first_use=False)
        url = "https://user:pw@example.com/a?api_key=abc"
        scrubbed = "https://example.com/a?api_key=[REDACTED]"

        error = ValueError(f"404 for url: {url}")
        structlog.get_logger("test_logger_scrubs_before_the_otel_mirror").error(
            "Fetching %s", url, url=url, error=error, exc_info=error
        )
    reset_otel_logs_for_tests()

    (record,) = [item.log_record for item in exporter.get_finished_logs()]
    assert record.body == f"Fetching {scrubbed}"
    assert record.attributes is not None
    assert dict(record.attributes) == {
        "logger": "test_logger_scrubs_before_the_otel_mirror",
        "url": scrubbed,
        "exception_type": "ValueError",
    }
    output = console.getvalue()
    assert "\x1b[" in output
    assert f"ValueError: 404 for url: {scrubbed}" in output
    assert scrubbed in output
    assert "api_key=abc" not in output
    assert "user:pw" not in output


@dataclasses.dataclass
class ActivityInfo:
    """Provide our own Activity Info for testing."""

    activity_id: int
    activity_type: str
    attempt: int
    task_queue: str
    workflow_id: str
    workflow_namespace: str
    workflow_run_id: str
    workflow_type: str


@pytest.fixture
def activity_environment(request):
    """Return a testing temporal ActivityEnvironment."""
    env = temporalio.testing.ActivityEnvironment()
    env.info = request.param
    return env


ID = str(uuid.uuid4())

# Mocking information for different workflows
ACTIVITY_INFOS = [
    # Batch exports
    ActivityInfo(
        activity_id=random.randint(1, 10000),
        activity_type="test-activity",
        attempt=random.randint(1, 10000),
        task_queue="batch-exports-task-queue",
        workflow_id=f"{ID}-{dt.datetime.now(dt.UTC)}",
        workflow_namespace="prod-us",
        workflow_type="s3-export",
        workflow_run_id=str(uuid.uuid4()),
    ),
    ActivityInfo(
        activity_id=random.randint(1, 10000),
        activity_type="test-activity",
        attempt=random.randint(1, 10000),
        task_queue="batch-exports-task-queue",
        workflow_id=f"{ID}-Backfill-{dt.datetime.now(dt.UTC)}",
        workflow_namespace="prod-us",
        workflow_type="backfill-batch-export",
        workflow_run_id=str(uuid.uuid4()),
    ),
    # Data warehouse
    ActivityInfo(
        activity_id=random.randint(1, 10000),
        activity_type="test-activity",
        attempt=random.randint(1, 10000),
        task_queue="data-warehouse-task-queue",
        workflow_id=f"{ID}-{dt.datetime.now(dt.UTC)}",
        workflow_namespace="prod-us",
        workflow_type="external-data-job",
        workflow_run_id=str(uuid.uuid4()),
    ),
    ActivityInfo(
        activity_id=random.randint(1, 10000),
        activity_type="test-activity",
        attempt=random.randint(1, 10000),
        task_queue="data-warehouse-task-queue",
        workflow_id=f"{ID}-{dt.datetime.now(dt.UTC)}",
        workflow_namespace="prod-us",
        workflow_type="data-modeling-run",
        workflow_run_id=str(uuid.uuid4()),
    ),
]


@pytest.mark.parametrize(
    "activity_environment",
    ACTIVITY_INFOS,
    indirect=True,
)
async def test_logger_binds_activity_context(
    log_capture,
    activity_environment,
):
    """Test whether our logger binds variables from a Temporal Activity."""

    def log_sync():
        """A simple function that just logs."""
        logger = structlog.get_logger()
        logger.info("Hi! This is an %s log from an activity", "info")

    async def log():
        """Async version that calls the simple function"""
        logger = structlog.get_logger()
        logger.info("Hi! This is an %s log from an activity", "info")
        await logger.ainfo("Hi! This is an %s log from an activity", "info")

    activities = map(temporalio.activity.defn, (log, log_sync))

    for activity in activities:
        if fut := activity_environment.run(activity):
            await fut
            assert len(log_capture.write_entries) == 2
        else:
            assert len(log_capture.write_entries) == 1

        for _ in range(len(log_capture.write_entries)):
            info_dict = json.loads(log_capture.write_entries.pop())
            assert info_dict["activity_id"] == activity_environment.info.activity_id
            assert info_dict["activity_type"] == activity_environment.info.activity_type
            assert info_dict["attempt"] == activity_environment.info.attempt
            assert info_dict["task_queue"] == activity_environment.info.task_queue
            assert info_dict["workflow_id"] == activity_environment.info.workflow_id
            assert info_dict["workflow_namespace"] == activity_environment.info.workflow_namespace
            assert info_dict["workflow_type"] == activity_environment.info.workflow_type
            assert info_dict["workflow_run_id"] == activity_environment.info.workflow_run_id


@time_machine.travel("2023-11-02 10:00:00.123123", tick=False)
@pytest.mark.parametrize(
    "activity_environment",
    ACTIVITY_INFOS,
    indirect=True,
)
@pytest.mark.parametrize("log_capture", [False], indirect=True)
async def test_logger_produces_to_log_queue_from_activity(activity_environment, queue):
    """Test whether our logger produces into a queue for async processing."""
    structlog.contextvars.bind_contextvars(team_id=2)

    def log_sync():
        """A simple function that logs with multiple loggers."""
        logger = structlog.get_logger("test_logger_produces_to_log_queue")
        produce_only = structlog.get_logger("test_produce_only", False, True)
        write_only = structlog.get_logger("test_write_only", True, False)

        logger.info("Hi! This is an external %s log from an activity", "info")
        produce_only.info("Hi! This is an external %s log from an activity", "info")
        write_only.info("Hi! This is an internal %s log from an activity", "info")

    async def log():
        """A simple async function that logs with multiple loggers."""
        logger = structlog.get_logger("test_logger_produces_to_log_queue")
        produce_only = structlog.get_logger("test_produce_only", False, True)
        write_only = structlog.get_logger("test_write_only", True, False)

        logger.info("Hi! This is an external %s log from an activity", "info")
        produce_only.info("Hi! This is an external %s log from an activity", "info")
        write_only.info("Hi! This is an internal %s log from an activity", "info")

        await logger.ainfo("Hi! This is an external %s log from an activity", "info")
        await produce_only.ainfo("Hi! This is an external %s log from an activity", "info")
        await write_only.ainfo("Hi! This is an internal %s log from an activity", "info")

    activities = map(temporalio.activity.defn, (log, log_sync))

    for activity in activities:
        if fut := activity_environment.run(activity):
            await fut

        while not queue.entries:
            # Let the loop run so messages have a chance to be inserted
            await asyncio.sleep(0)

        assert len(queue.entries) == 2 or len(queue.entries) == 4

        for _ in range(len(queue.entries)):
            message_dict = json.loads(queue.entries.pop().decode("utf-8"))
            log_source, log_source_id = resolve_log_source(
                activity_environment.info.workflow_type, activity_environment.info.workflow_id
            )

            assert message_dict["instance_id"] == activity_environment.info.workflow_run_id
            assert message_dict["level"] == "info"
            assert message_dict["log_source"] == log_source
            assert message_dict["log_source_id"] == log_source_id
            assert message_dict["message"] == "Hi! This is an external info log from an activity"
            assert message_dict["team_id"] == 2
            assert message_dict["timestamp"] == "2023-11-02 10:00:00.123123"


@pytest.fixture
def log_entries_table():
    """Manage log_entries table for testing."""
    # Each test gets its own consumer group because ClickHouse leaves a dropped table's
    # consumer registered with the broker until its session.timeout.ms elapses. Sharing
    # one group would make every test after the first wait out that stale member's
    # rebalance before its own messages are assigned to it.
    sync_execute(KAFKA_LOG_ENTRIES_TABLE_SQL(group=f"test_log_entries_{uuid.uuid4().hex}"))
    sync_execute(LOG_ENTRIES_TABLE_MV_SQL)
    sync_execute(TRUNCATE_LOG_ENTRIES_TABLE_SQL)

    yield LOG_ENTRIES_TABLE

    sync_execute(f"DROP TABLE {LOG_ENTRIES_TABLE}_mv")
    sync_execute(f"DROP TABLE kafka_{LOG_ENTRIES_TABLE}")
    sync_execute(TRUNCATE_LOG_ENTRIES_TABLE_SQL)


async def wait_for_queue_entries(queue):
    iterations = 0
    while not queue.entries:
        await asyncio.sleep(0)

        iterations += 1
        if iterations > 10:
            raise TimeoutError("Timedout waiting for logs")


@pytest.mark.django_db
@pytest.mark.parametrize(
    "activity_environment",
    ACTIVITY_INFOS,
    indirect=True,
)
@pytest.mark.parametrize("log_capture", [False], indirect=True)
async def test_logger_produces_to_kafka_from_activity(activity_environment, producer, queue, log_entries_table):
    """Test whether our log entries logger produces messages to Kafka.

    We also check if those messages are ingested into ClickHouse.

    Notice that we give each log message that is ingested into ClickHouse a different
    `team_id` parameter. This is because The `log_entries` table is a ReplacingMergeTree
    table that will remove duplicate log entries. So, since the table is ordered by a key
    that contains `team_id`, we give each log a different `team_id` to avoid automatic
    duplicate removal.
    """

    async def log():
        """A simple async function that logs with multiple loggers."""
        logger = structlog.get_logger("test_logger_produces_to_kafka")
        produce_only = structlog.get_logger("test_produce_only", False, True)
        write_only = structlog.get_logger("test_write_only", True, False)

        logger.info("Hi! This is an external %s log from an activity", "info", team_id=1)
        produce_only.info("Hi! This is an external %s log from an activity", "info", team_id=2)
        write_only.info("Hi! This is an internal %s log from an activity", "info")

        await logger.ainfo("Hi! This is an external %s log from an activity", "info", team_id=3)
        await produce_only.ainfo("Hi! This is an external %s log from an activity", "info", team_id=4)
        await write_only.ainfo("Hi! This is an internal %s log from an activity", "info", team_id=9999)

    def log_sync():
        """A simple function that logs with multiple loggers."""
        logger = structlog.get_logger("test_logger_produces_to_kafka")
        produce_only = structlog.get_logger("test_produce_only", False, True)
        write_only = structlog.get_logger("test_write_only", True, False)

        logger.info("Hi! This is an external %s log from an activity", "info", team_id=5)
        produce_only.info("Hi! This is an external %s log from an activity", "info", team_id=6)
        write_only.info("Hi! This is an internal %s log from an activity", "info", team_id=9999)

    activities = map(temporalio.activity.defn, (log, log_sync))

    team_id_producer_counter = 1
    team_id_row_counter = 1

    log_source, log_source_id = resolve_log_source(
        activity_environment.info.workflow_type, activity_environment.info.workflow_id
    )

    for activity in activities:
        with time_machine.travel("2024-01-01 00:00:00", tick=False):
            if fut := activity_environment.run(activity):
                await fut

        await wait_for_queue_entries(queue)

        assert len(queue.entries) == 2 or len(queue.entries) == 4

        await queue.join()
        queue.entries = []

        entries_captured = len(producer.entries)
        assert entries_captured == 2 or entries_captured == 4

        await producer.flush()

        for _ in range(len(producer.entries)):
            entry = producer.entries.pop(0)

            assert entry["topic"] == KAFKA_LOG_ENTRIES
            assert entry["key"] is None

            log_dict = json.loads(entry["value"].decode("utf-8"))

            assert log_dict["instance_id"] == activity_environment.info.workflow_run_id
            assert log_dict["level"] == "info"
            assert log_dict["log_source"] == log_source
            assert log_dict["log_source_id"] == log_source_id
            assert log_dict["message"] == "Hi! This is an external info log from an activity"
            assert log_dict["team_id"] == team_id_producer_counter
            assert log_dict["timestamp"] == "2024-01-01 00:00:00.000000"

            team_id_producer_counter += 1

        results = sync_execute(
            f"SELECT instance_id, level, log_source, log_source_id, message, team_id, timestamp FROM {log_entries_table} WHERE instance_id = '{activity_environment.info.workflow_run_id}' ORDER BY team_id ASC"
        )

        iterations = 0
        while not len(results) == entries_captured:
            # It may take a bit for CH to ingest.
            await asyncio.sleep(1)
            results = sync_execute(
                f"SELECT instance_id, level, log_source, log_source_id, message, team_id, timestamp FROM {log_entries_table} WHERE instance_id = '{activity_environment.info.workflow_run_id}' ORDER BY team_id ASC"
            )

            iterations += 1
            if iterations > 10:
                raise TimeoutError("Timedout waiting for logs")

        for row in results:
            assert row[0] == activity_environment.info.workflow_run_id
            assert row[1] == "info"
            assert row[2] == log_source
            assert row[3] == log_source_id
            assert row[4] == "Hi! This is an external info log from an activity"
            assert row[5] == team_id_row_counter
            assert row[6].isoformat() == "2024-01-01T00:00:00+00:00"
            team_id_row_counter += 1

        sync_execute(f"TRUNCATE {log_entries_table}")


FIRST_WORKFLOW_TEAM_ID = 60


@temporalio.workflow.defn(name="external-data-job")
class TestWorkflow:
    @temporalio.workflow.run
    async def run(self):
        logger = structlog.get_logger("test_logger_produces_from_workflow")
        produce_only = structlog.get_logger("test_produce_only", False, True)
        write_only = structlog.get_logger("test_write_only", True, False)

        logger.info("Hi! This is an external %s log from a workflow", "info", team_id=FIRST_WORKFLOW_TEAM_ID)
        produce_only.info("Hi! This is an external %s log from a workflow", "info", team_id=FIRST_WORKFLOW_TEAM_ID + 1)
        write_only.info(
            "Hi! This is an internal %s log from a workflow. You should not see this.",
            "info",
            team_id=FIRST_WORKFLOW_TEAM_ID + 2,
        )


@time_machine.travel("2023-11-02 10:00:00.123123", tick=False)
@pytest.mark.parametrize("log_capture", [False], indirect=True)
async def test_logger_produces_to_log_queue_from_workflow(queue):
    """Test whether our logger produces into a queue for async processing."""

    workflow_id = str(uuid.uuid4())
    task_queue = "logging-test-task-queue"

    async with await WorkflowEnvironment.start_time_skipping() as workflow_environment:
        async with Worker(
            workflow_environment.client,
            task_queue=task_queue,
            workflows=[TestWorkflow],
            activities=[],
            workflow_runner=UnsandboxedWorkflowRunner(),
        ):
            await workflow_environment.client.execute_workflow(
                TestWorkflow.run,
                id=workflow_id,
                task_queue=task_queue,
                retry_policy=RetryPolicy(maximum_attempts=1),
                execution_timeout=dt.timedelta(seconds=5),
            )

    iterations = 0
    while not queue.entries:
        await asyncio.sleep(0)

        iterations += 1
        if iterations > 10:
            raise TimeoutError("Timedout waiting for logs")

    assert len(queue.entries) == 2
    entries = sorted([json.loads(entry.decode("utf-8")) for entry in queue.entries], key=operator.itemgetter("team_id"))

    for index, message_dict in enumerate(entries):
        log_source, log_source_id = resolve_log_source("external-data-job", workflow_id)

        assert message_dict["instance_id"]
        assert message_dict["level"] == "info"
        assert message_dict["log_source"] == log_source
        assert message_dict["log_source_id"] == log_source_id
        assert message_dict["message"] == "Hi! This is an external info log from a workflow"
        assert message_dict["team_id"] == FIRST_WORKFLOW_TEAM_ID + index
        assert message_dict["timestamp"] == "2023-11-02 10:00:00.123123"


@pytest.mark.django_db
@pytest.mark.parametrize("log_capture", [False], indirect=True)
async def test_logger_produces_to_kafka_from_workflow(producer, queue, log_entries_table):
    """Test whether our log entries logger produces messages to Kafka.

    We also check if those messages are ingested into ClickHouse.

    Notice that we give each log message that is ingested into ClickHouse a different
    `team_id` parameter. This is because The `log_entries` table is a ReplacingMergeTree
    table that will remove duplicate log entries. So, since the table is ordered by a key
    that contains `team_id`, we give each log a different `team_id` to avoid automatic
    duplicate removal.
    """

    workflow_id = str(uuid.uuid4())
    task_queue = "logging-test-task-queue"

    async with await WorkflowEnvironment.start_time_skipping() as workflow_environment:
        async with Worker(
            workflow_environment.client,
            task_queue=task_queue,
            workflows=[TestWorkflow],
            activities=[],
            workflow_runner=UnsandboxedWorkflowRunner(),
        ):
            with time_machine.travel("2024-01-01 00:00:00", tick=False):
                await workflow_environment.client.execute_workflow(
                    TestWorkflow.run,
                    id=workflow_id,
                    task_queue=task_queue,
                    retry_policy=RetryPolicy(maximum_attempts=1),
                    execution_timeout=dt.timedelta(seconds=5),
                )

    await wait_for_queue_entries(queue)

    assert len(queue.entries) == 2

    await queue.join()
    queue.entries = []

    entries_captured = len(producer.entries)
    assert entries_captured == 2

    await producer.flush()

    log_source, log_source_id = resolve_log_source("external-data-job", workflow_id)

    for i in range(entries_captured):
        entry = producer.entries.pop(0)

        assert entry["topic"] == KAFKA_LOG_ENTRIES
        assert entry["key"] is None

        log_dict = json.loads(entry["value"].decode("utf-8"))

        assert log_dict["instance_id"]
        assert log_dict["level"] == "info"
        assert log_dict["log_source"] == log_source
        assert log_dict["log_source_id"] == log_source_id
        assert log_dict["message"] == "Hi! This is an external info log from a workflow"
        assert log_dict["team_id"] == FIRST_WORKFLOW_TEAM_ID + i
        assert log_dict["timestamp"] == "2024-01-01 00:00:00.000000"

    # The fixture's consumer group is new, so it replays the topic from the start and
    # ingests rows produced by earlier tests. Scope the query to this workflow's own
    # rows instead of counting everything in the table.
    instance_id = log_dict["instance_id"]
    query = (
        f"SELECT instance_id, level, log_source, log_source_id, message, team_id, timestamp "
        f"FROM {log_entries_table} WHERE instance_id = '{instance_id}' ORDER BY team_id ASC"
    )

    results = sync_execute(query)

    iterations = 0
    while not len(results) == entries_captured:
        # It may take a bit for CH to ingest.
        await asyncio.sleep(1)
        results = sync_execute(query)

        iterations += 1
        if iterations > 10:
            raise TimeoutError("Timedout waiting for logs")

    for index, row in enumerate(results):
        assert row[0] == instance_id
        assert row[1] == "info"
        assert row[2] == log_source
        assert row[3] == log_source_id
        assert row[4] == "Hi! This is an external info log from a workflow"
        assert row[5] == FIRST_WORKFLOW_TEAM_ID + index
        assert row[6].isoformat() == "2024-01-01T00:00:00+00:00"


def test_resolve_log_source_unmapped_workflow_type():
    assert resolve_log_source("ducklake-copy-data-imports", "ducklake-copy-123") == (
        "temporal_workflow",
        "ducklake-copy-data-imports",
    )


@pytest.mark.parametrize(
    "workflow_type,expected_source,expected_source_id",
    [
        ("fixture-workflow", "fixture_source", "run-1"),
        ("external-data-job", "fixture_source", "run-1"),
        ("other-workflow", "temporal_workflow", "other-workflow"),
        ("broken-workflow", "temporal_workflow", "broken-workflow"),
    ],
)
def test_log_messages_renderer_asks_declared_resolvers_first(workflow_type, expected_source, expected_source_id):
    from posthog.temporal.common.logger import Logger, LogMessagesRenderer

    def resolver(workflow_type: str, workflow_id: str) -> tuple[str, str] | None:
        if workflow_type == "broken-workflow":
            raise ValueError("broken resolver")
        if workflow_type in ("fixture-workflow", "external-data-job"):
            return ("fixture_source", workflow_id)
        return None

    renderer = LogMessagesRenderer(event_key="msg", log_sources=(resolver,))
    event_dict = {
        "msg": "a line",
        "level": "info",
        "team_id": 2,
        "timestamp": "2024-01-01 00:00:00.000000",
        "workflow_type": workflow_type,
        "workflow_id": "run-1",
        "workflow_run_id": "abc-run-id",
    }

    with patch("posthog.temporal.common.logger.capture_exception") as capture:
        rendered = renderer(logger=cast(Logger, None), name="info", event_dict=event_dict)
    assert rendered["produce_message"] is not None
    assert capture.called == (workflow_type == "broken-workflow")

    payload = json.loads(rendered["produce_message"].decode("utf-8"))
    assert (payload["log_source"], payload["log_source_id"]) == (expected_source, expected_source_id)


def test_resolve_log_source_dwh_cdp_producer_job():
    source, source_id = resolve_log_source(
        "dwh-cdp-producer-job", "dwh-cdp-producer-job-019bdc25-3569-0000-9f32-e7d02775304b"
    )

    assert source == "dwh_cdp_producer_job"
    assert source_id == "019bdc25-3569-0000-9f32-e7d02775304b"


@pytest.mark.parametrize(
    "instance_override,expected_instance_id",
    [({}, "abc-run-id"), ({"instance_id": "one-send"}, "one-send")],
)
def test_log_messages_renderer_event_level_log_source_override(instance_override, expected_instance_id):
    """Per-event log_source_id (and log_source) overrides feed into the produce message.

    CDC extraction relies on this so per-schema log lines can route under each schema
    even though the workflow is source-scoped.
    """
    from posthog.temporal.common.logger import LogMessagesRenderer

    renderer = LogMessagesRenderer(event_key="msg")
    event_dict = {
        "msg": "per-schema line",
        "level": "info",
        "team_id": 2,
        "timestamp": "2024-01-01 00:00:00.000000",
        "workflow_type": "cdc-extraction",
        "workflow_id": "cdc-extraction-019bdc25-3569-0000-9f32-e7d02775304b-2026-05-06T18:40:00Z",
        "workflow_run_id": "abc-run-id",
        "log_source_id": "019df430-79ff-0000-4434-e9fc02f7216b",  # per-schema override
        **instance_override,
    }

    # `LogMessagesRenderer.__call__` ignores the logger arg in this branch; cast to satisfy mypy.
    from posthog.temporal.common.logger import Logger

    rendered = renderer(logger=cast(Logger, None), name="info", event_dict=event_dict)
    assert rendered["produce_message"] is not None

    payload = json.loads(rendered["produce_message"].decode("utf-8"))
    assert payload["log_source"] == "external_data_jobs"
    assert payload["log_source_id"] == "019df430-79ff-0000-4434-e9fc02f7216b"
    assert payload["instance_id"] == expected_instance_id


def test_log_messages_renderer_keeps_structured_fields_out_of_the_produce_message():
    """Only the message text reaches `log_entries`; other event keys stay in the written log.

    Callers rely on this to keep sensitive values (compiled SQL, credentials) out of the rows
    users can read, by passing them as fields instead of interpolating them into the message.
    """
    from posthog.temporal.common.logger import Logger, LogMessagesRenderer

    renderer = LogMessagesRenderer(event_key="msg")
    event_dict = {
        "msg": "Running clickhouse query",
        "query": "SELECT secret_column FROM some_private_table",
        "level": "debug",
        "team_id": 2,
        "timestamp": "2024-01-01 00:00:00.000000",
        "workflow_type": "data-modeling-materialize-view",
        "workflow_id": "materialize-view-abc-def",
        "workflow_run_id": "abc-run-id",
        "log_source": "data_modeling_run",
        "log_source_id": "019df430-79ff-0000-4434-e9fc02f7216b",
    }

    rendered = renderer(logger=cast(Logger, None), name="debug", event_dict=event_dict)

    assert rendered["produce_message"] is not None
    assert rendered["write_message"] is not None

    produced = rendered["produce_message"].decode("utf-8")
    assert json.loads(produced)["message"] == "Running clickhouse query"
    assert "secret_column" not in produced
    assert "secret_column" in rendered["write_message"]


def test_log_messages_renderer_appends_resource_to_message():
    """`resource_name` / `resource` in the event dict gets appended to the produce message text.

    CDC schemas with `cdc_table_mode='both'` produce two parallel batches per logical event
    (one per write target). Without the inline marker the Syncs UI shows two identical-looking
    rows; the marker keeps them distinguishable.
    """
    from posthog.temporal.common.logger import Logger, LogMessagesRenderer

    renderer = LogMessagesRenderer(event_key="msg")
    event_dict = {
        "msg": "cdc_batch_written",
        "level": "info",
        "team_id": 2,
        "timestamp": "2024-01-01 00:00:00.000000",
        "workflow_type": "cdc-extraction",
        "workflow_id": "cdc-extraction-019bdc25-3569-0000-9f32-e7d02775304b-2026-05-06T18:40:00Z",
        "workflow_run_id": "abc-run-id",
        "log_source_id": "019df430-79ff-0000-4434-e9fc02f7216b",
        "resource": "example_table_cdc",
    }

    rendered = renderer(logger=cast(Logger, None), name="info", event_dict=event_dict)
    produced = rendered["produce_message"]
    assert produced is not None
    payload = json.loads(produced.decode("utf-8"))
    assert payload["message"] == "cdc_batch_written [example_table_cdc]"

    # `resource_name` (consumer-side contextvar) works too.
    event_dict2 = dict(event_dict)
    event_dict2.pop("resource")
    event_dict2["resource_name"] = "example_table"
    event_dict2["msg"] = "batch_picked_up"
    rendered2 = renderer(logger=cast(Logger, None), name="info", event_dict=event_dict2)
    produced2 = rendered2["produce_message"]
    assert produced2 is not None
    payload2 = json.loads(produced2.decode("utf-8"))
    assert payload2["message"] == "batch_picked_up [example_table]"

    # Lines without a resource marker render unchanged.
    event_dict3 = dict(event_dict)
    event_dict3.pop("resource")
    event_dict3["msg"] = "cdc_extract_completed"
    rendered3 = renderer(logger=cast(Logger, None), name="info", event_dict=event_dict3)
    produced3 = rendered3["produce_message"]
    assert produced3 is not None
    payload3 = json.loads(produced3.decode("utf-8"))
    assert payload3["message"] == "cdc_extract_completed"

    # `batch_index` appends after the resource marker so consecutive batches are distinct.
    event_dict4 = dict(event_dict)
    event_dict4["msg"] = "batch_picked_up"
    event_dict4["batch_index"] = 2
    rendered4 = renderer(logger=cast(Logger, None), name="info", event_dict=event_dict4)
    produced4 = rendered4["produce_message"]
    assert produced4 is not None
    payload4 = json.loads(produced4.decode("utf-8"))
    assert payload4["message"] == "batch_picked_up [example_table_cdc] #2"

    # `batch_index` alone (no resource) still appends.
    event_dict5 = dict(event_dict)
    event_dict5.pop("resource")
    event_dict5["msg"] = "batch_failed_will_retry"
    event_dict5["batch_index"] = 0
    rendered5 = renderer(logger=cast(Logger, None), name="info", event_dict=event_dict5)
    produced5 = rendered5["produce_message"]
    assert produced5 is not None
    payload5 = json.loads(produced5.decode("utf-8"))
    assert payload5["message"] == "batch_failed_will_retry #0"


def test_log_messages_renderer_does_not_append_for_non_data_warehouse_log_sources():
    """Other Temporal workflows (batch exports, data modeling, etc.) must not see their
    message text reshaped by the CDC-targeted resource/batch_index appender."""
    from posthog.temporal.common.logger import Logger, LogMessagesRenderer

    renderer = LogMessagesRenderer(event_key="msg")
    event_dict = {
        "msg": "batch_export_started",
        "level": "info",
        "team_id": 2,
        "timestamp": "2024-01-01 00:00:00.000000",
        "workflow_type": "s3-batch-export",
        "workflow_id": "019bdc25-3569-0000-9f32-e7d02775304b-2024-01-01T00:00:00",
        "workflow_run_id": "run-id",
        # Even if a batch_export happens to log these fields, message must be unchanged.
        "resource_name": "should_not_appear",
        "batch_index": 42,
    }

    rendered = renderer(logger=cast(Logger, None), name="info", event_dict=event_dict)
    produced = rendered["produce_message"]
    assert produced is not None
    payload = json.loads(produced.decode("utf-8"))
    assert payload["message"] == "batch_export_started"


def test_resolve_log_source_cdc_extraction():
    # CDC schedule fires workflows with id `cdc-extraction-{source_uuid}-{iso_ts}`. The renderer
    # uses the source uuid as the default log_source_id; per-schema log lines override it at emit time.
    source, source_id = resolve_log_source(
        "cdc-extraction",
        "cdc-extraction-019bdc25-3569-0000-9f32-e7d02775304b-2026-05-06T18:40:00Z",
    )

    assert source == "external_data_jobs"
    assert source_id == "019bdc25-3569-0000-9f32-e7d02775304b"


def test_logger_skips_produce_when_its_loop_is_closed():
    loop = asyncio.new_event_loop()
    loop.close()

    Logger("test", queue=asyncio.Queue(), loop=loop).produce(b"late message")


class _RecordingProducer:
    def __init__(self) -> None:
        self.enqueued: list[tuple[str, list]] = []

    def enqueue(self, source: str, entries: list) -> None:
        self.enqueued.append((source, list(entries)))

    def flush(self) -> None:
        pass


@pytest.mark.parametrize(
    "workflow_type, workflow_id, expected_source, expected_source_id",
    [
        ("external-data-job", "schema-1-2024-01-01T00:00:00Z", "external_data_jobs", "schema-1"),
        ("some-unmapped-workflow", "wf-1", "temporal_workflow", "some-unmapped-workflow"),
    ],
)
def test_internal_logs_sink_sends_rendered_messages_with_a_source(
    workflow_type: str, workflow_id: str, expected_source: str, expected_source_id: str
) -> None:
    from posthog.temporal.common.internal_logs import InternalLogsSink
    from posthog.temporal.common.logger import Logger, LogMessagesRenderer

    from products.logs.backend.facade.internal_logs import InternalLogEntry

    rendered = LogMessagesRenderer(event_key="msg")(
        logger=cast(Logger, None),
        name="info",
        event_dict={
            "msg": "synced 3 rows",
            "level": "info",
            "team_id": 2,
            "timestamp": "2024-01-01 00:00:00.123456",
            "workflow_type": workflow_type,
            "workflow_id": workflow_id,
            "workflow_run_id": "run-1",
        },
    )
    producer = _RecordingProducer()
    sink = InternalLogsSink(cast(typing.Any, producer))

    if rendered["produce_message"] is not None:
        sink.offer(rendered["produce_message"])

    assert producer.enqueued == [
        (
            expected_source,
            [
                InternalLogEntry(
                    team_id=2,
                    log_source_id=expected_source_id,
                    instance_id="run-1",
                    timestamp=dt.datetime(2024, 1, 1, 0, 0, 0, 123456),
                    level="info",
                    message="synced 3 rows",
                )
            ],
        )
    ]


class _ImmediateKafkaProducer:
    async def produce(self, **kwargs: typing.Any) -> "asyncio.Future[None]":
        delivered: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        delivered.set_result(None)
        return delivered

    async def flush(self) -> None:
        pass

    async def close(self) -> None:
        pass


class _RecordingSink:
    def __init__(self) -> None:
        self.events: list[str] = []

    def offer(self, message: bytes) -> None:
        self.events.append(f"offer {message.decode()}")

    async def drain(self) -> None:
        self.events.append("drain")


async def test_log_producer_drains_internal_logs_after_the_last_queued_message_when_it_stops() -> None:
    from posthog.temporal.common.logger import KafkaLogProducerFromQueueAsync

    queue: asyncio.Queue[bytes] = asyncio.Queue()
    sink = _RecordingSink()
    log_producer = KafkaLogProducerFromQueueAsync(
        queue=queue, producer=cast(typing.Any, _ImmediateKafkaProducer()), internal_logs=cast(typing.Any, sink)
    )
    listen_task = asyncio.create_task(log_producer.listen())
    for message in (b"first", b"second"):
        queue.put_nowait(message)

    await queue.join()
    listen_task.cancel()
    await asyncio.wait([listen_task])

    assert sink.events == ["offer first", "offer second", "drain"]


@pytest.mark.parametrize(
    "workflow_id,expected_source_id",
    [
        pytest.param(
            "019bdc25-3569-0000-9f32-e7d02775304b-2026-09-30T12:00:00Z",
            "019bdc25-3569-0000-9f32-e7d02775304b",
            id="schedule_run",
        ),
        pytest.param(
            "019bdc25-3569-0000-9f32-e7d02775304b-queue-8f2c1d9e",
            "019bdc25-3569-0000-9f32-e7d02775304b",
            id="queue_run",
        ),
        pytest.param(
            "019bdc25-3569-0000-9f32-e7d02775304b-admin-sync-1759233600",
            "019bdc25-3569-0000-9f32-e7d02775304b",
            id="ad_hoc_run",
        ),
        pytest.param(
            "019bdc25-3569-0000-9f32-e7d02775304b",
            "019bdc25-3569-0000-9f32-e7d02775304b",
            id="bare_schema_id",
        ),
        pytest.param("my-custom-run-2026-09-30T12:00:00Z", "my-custom-run", id="not_a_uuid"),
        pytest.param(
            "019bdc25-3569-0000-9f32-e7d02775304bx-2026-09-30T12:00:00Z",
            "019bdc25-3569-0000-9f32-e7d02775304bx",
            id="uuid_run_into_other_characters",
        ),
    ],
)
def test_resolve_log_source_external_data_job(workflow_id: str, expected_source_id: str) -> None:
    source, source_id = resolve_log_source("external-data-job", workflow_id)

    assert source == "external_data_jobs"
    assert source_id == expected_source_id
