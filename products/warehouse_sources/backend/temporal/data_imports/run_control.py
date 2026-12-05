"""What an extraction run needs from its runtime, so the extraction body does not call `activity.info()`."""

import asyncio
import threading
import contextlib
from collections.abc import AsyncIterator, Callable

from posthog.dataclasses import frozen
from posthog.temporal.common.activity_context import current_workflow_id, current_workflow_run_id
from posthog.temporal.common.heartbeat import LivenessHeartbeater
from posthog.temporal.common.shutdown import ShutdownMonitor, WorkerShuttingDownError

from products.warehouse_sources.backend.temporal.data_imports.import_attempt import current_import_attempt


@frozen
class RunControl:
    heartbeat: Callable[[], contextlib.AbstractAsyncContextManager[object]]
    shutdown_monitor: ShutdownMonitor
    # 1-based.
    attempt: int
    workflow_id: str | None
    workflow_run_id: str | None
    # True when the run holds the V3 pipeline lock under `workflow_run_id`.
    verify_v3_lock: bool
    # Seconds the monitor waited after the shutdown signal before it reported the shutdown.
    shutdown_grace_seconds: float = 0.0


@contextlib.asynccontextmanager
async def no_heartbeat() -> AsyncIterator[None]:
    yield


def temporal_run_control(shutdown_grace_seconds: float = 0.0) -> RunControl:
    """The control for a run inside a Temporal activity."""
    return RunControl(
        heartbeat=lambda: LivenessHeartbeater(factor=30),
        shutdown_monitor=ShutdownMonitor(grace_seconds=shutdown_grace_seconds),
        shutdown_grace_seconds=shutdown_grace_seconds,
        attempt=current_import_attempt(),
        workflow_id=current_workflow_id(),
        workflow_run_id=current_workflow_run_id(),
        verify_v3_lock=True,
    )


class EventShutdownMonitor(ShutdownMonitor):
    """A `ShutdownMonitor` that follows an `asyncio.Event` instead of the Temporal worker.

    The monitor adds no grace: the owner sets the event when the run must stop.
    """

    def __init__(
        self,
        shutdown_event: asyncio.Event,
        *,
        activity_id: str,
        activity_type: str,
        task_queue: str,
        attempt: int,
        workflow_id: str | None,
        workflow_type: str | None,
    ) -> None:
        super().__init__()
        self._shutdown_event = shutdown_event
        self._activity_id = activity_id
        self._activity_type = activity_type
        self._task_queue = task_queue
        self._attempt = attempt
        self._workflow_id = workflow_id
        self._workflow_type = workflow_type
        self._report_lock = threading.Lock()

    def _report_shutdown(self) -> None:
        # A check can see the injected event before the watcher task runs, and the run can then
        # leave the monitor at once. So the first caller of either kind runs the callbacks.
        with self._report_lock:
            if self._is_shutdown_event_sync.is_set():
                return
            self._record_shutdown_time()
            self._run_shutdown_callbacks()
            self._is_shutdown_event_sync.set()

    def start(self) -> None:
        async def monitor() -> None:
            await self._shutdown_event.wait()
            self._report_shutdown()
            self._is_shutdown_event.set()

        self._monitor_shutdown_task = asyncio.create_task(monitor())

    def start_sync(self) -> None:
        # No thread is necessary: `is_worker_shutdown` reads the event, which is safe from any thread.
        return None

    def stop_sync(self) -> None:
        return None

    def is_worker_shutdown(self) -> bool:
        if self._shutdown_event.is_set():
            self._report_shutdown()
        return super().is_worker_shutdown()

    def raise_if_is_worker_shutdown(self) -> None:
        if self.is_worker_shutdown():
            self.logger.debug("Worker is shutting down.")
            raise WorkerShuttingDownError(
                self._activity_id,
                self._activity_type,
                self._task_queue,
                self._attempt,
                self._workflow_id,
                self._workflow_type,
            )
