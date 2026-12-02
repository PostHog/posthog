import json
import logging
from datetime import timedelta

import pytest

from django.test import AsyncClient, override_settings

from google.protobuf import json_format
from temporalio import activity, workflow
from temporalio.api.common.v1 import Payload, Payloads
from temporalio.api.enums.v1 import EventType
from temporalio.converter import (
    StorageDriverClaim,
    StorageDriverRetrieveContext,
    StorageDriverSelectContext,
    StorageDriverStoreContext,
    StorageDriverWorkflowInfo,
)
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Worker

from posthog.storage import object_storage
from posthog.temporal.common.client import connect

from products.signals.backend.facade.temporal_payloads import signal_payload_storage


@activity.defn
async def echo_batch(batch: list[str]) -> list[str]:
    return batch


@workflow.defn(name="buffer-signals", sandboxed=False)
class BufferPayloadRoundTrip:
    def __init__(self) -> None:
        self.submitted: list[str] | None = None

    @workflow.signal
    def submit(self, batch: list[str]) -> None:
        self.submitted = batch

    @workflow.run
    async def run(self, batch: list[str], resumed: bool) -> list[str]:
        if resumed:
            return batch
        await workflow.wait_condition(lambda: self.submitted is not None)
        assert self.submitted == batch
        echoed = await workflow.execute_activity(echo_batch, batch, start_to_close_timeout=timedelta(seconds=30))
        workflow.continue_as_new(args=[echoed, True])


@pytest.mark.asyncio
async def test_large_batch_crosses_temporal_as_references(monkeypatch, caplog):
    caplog.set_level(logging.INFO, logger="temporalio.workflow")
    caplog.set_level(logging.INFO, logger="temporalio.activity")
    objects: dict[str, bytes] = {}
    monkeypatch.setattr(object_storage, "write", objects.__setitem__)
    monkeypatch.setattr(object_storage, "read_bytes", objects.get)
    batch = [f"observation-{i}-" + "x" * 4500 for i in range(500)]
    async with await WorkflowEnvironment.start_time_skipping() as env:
        host, port = env.client.service_client.config.target_host.rsplit(":", 1)
        with override_settings(OBJECT_STORAGE_ENABLED=True, SIGNALS_TEMPORAL_PAYLOAD_OFFLOAD_ENABLED=True):
            client = await connect(host, port, env.client.namespace, add_otel_tracing_interceptor=False)
            async with Worker(
                client, task_queue="payloads", workflows=[BufferPayloadRoundTrip], activities=[echo_batch]
            ):
                handle = await client.start_workflow(
                    BufferPayloadRoundTrip.run,
                    args=[batch, False],
                    id="buffer-signals-7",
                    task_queue="payloads",
                    execution_timeout=timedelta(minutes=1),
                )
                await client.get_workflow_handle(handle.id).signal("submit", batch)
                assert await handle.result() == batch

        with override_settings(SIGNALS_TEMPORAL_PAYLOAD_OFFLOAD_ENABLED=False):
            reader = await connect(host, port, env.client.namespace, add_otel_tracing_interceptor=False)
        history = await client.get_workflow_handle(handle.id, run_id=handle.first_execution_run_id).fetch_history()
        events = {e.event_type: e for e in history.events}
        started = events[EventType.EVENT_TYPE_WORKFLOW_EXECUTION_STARTED].workflow_execution_started_event_attributes
        signaled = events[EventType.EVENT_TYPE_WORKFLOW_EXECUTION_SIGNALED].workflow_execution_signaled_event_attributes
        scheduled = events[EventType.EVENT_TYPE_ACTIVITY_TASK_SCHEDULED].activity_task_scheduled_event_attributes
        completed = events[EventType.EVENT_TYPE_ACTIVITY_TASK_COMPLETED].activity_task_completed_event_attributes
        continued = events[
            EventType.EVENT_TYPE_WORKFLOW_EXECUTION_CONTINUED_AS_NEW
        ].workflow_execution_continued_as_new_event_attributes
        assert started.input.payloads[1].metadata["encoding"] == b"binary/encrypted"
        for payload in (
            started.input.payloads[0],
            signaled.input.payloads[0],
            scheduled.input.payloads[0],
            completed.result.payloads[0],
            continued.input.payloads[0],
        ):
            assert payload.external_payloads[0].size_bytes > 2 * 1024 * 1024
            assert payload.ByteSize() < 1024
            assert await reader.data_converter.decode([payload]) == [batch]
        assert all(b"observation-" not in body for body in objects.values())
        monkeypatch.setenv("TEMPORAL_CODEC_AUTH_TOKEN", "test-token")
        response = await AsyncClient().post(
            "/decode",
            json_format.MessageToJson(started.input),
            content_type="application/json",
            headers={"Authorization": "Bearer test-token", "Origin": "http://localhost:8081"},
        )
        assert response.status_code == 200
        decoded = json_format.Parse(response.content, Payloads()).payloads
        assert [json.loads(p.data) for p in decoded] == [batch, False]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "digest,data,error",
    [
        ("../elsewhere", None, ValueError),
        ("a" * 64, None, object_storage.ObjectStorageError),
        ("a" * 64, b"wrong object", object_storage.ObjectStorageError),
    ],
)
async def test_unreadable_signal_payload_is_rejected(monkeypatch, digest, data, error):
    monkeypatch.setattr(object_storage, "read_bytes", lambda key: data)
    with pytest.raises(error):
        await (
            signal_payload_storage()
            .drivers[0]
            .retrieve(StorageDriverRetrieveContext(), [StorageDriverClaim({"sha256": digest})])
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "enabled,encoding,error",
    [
        (False, b"binary/encrypted", object_storage.ObjectStorageError),
        (True, b"json/plain", ValueError),
    ],
)
async def test_unavailable_or_unencrypted_writes_do_not_produce_references(enabled, encoding, error):
    with override_settings(OBJECT_STORAGE_ENABLED=enabled), pytest.raises(error):
        await (
            signal_payload_storage()
            .drivers[0]
            .store(StorageDriverStoreContext(), [Payload(metadata={"encoding": encoding})])
        )


@pytest.mark.parametrize(
    "workflow_type,workflow_id,eligible",
    [
        ("signal-emitter", "example", True),
        ("team-signal-grouping-v2", "example", True),
        ("another-workflow", "buffer-signals-7", False),
        (None, "team-signal-grouping-v2-7", True),
        (None, "buffer-signals-7-extra", False),
    ],
)
def test_storage_selector_limits_writes_to_signal_pipeline(workflow_type, workflow_id, eligible):
    store = signal_payload_storage(write_enabled=True)
    assert store.driver_selector is not None
    target = StorageDriverWorkflowInfo(namespace="default", id=workflow_id, type=workflow_type)
    assert bool(store.driver_selector(StorageDriverSelectContext(target=target), Payload())) == eligible
