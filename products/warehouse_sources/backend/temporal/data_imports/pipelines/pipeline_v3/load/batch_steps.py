import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import TYPE_CHECKING, Literal

from posthog.dataclasses import frozen

from products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.load.metrics import (
    BATCH_STEP_DURATION_SECONDS,
)
from products.warehouse_sources.backend.temporal.data_imports.workload_report import report_phase

if TYPE_CHECKING:
    from products.warehouse_sources.backend.models.external_data_job import ExternalDataJob
    from products.warehouse_sources.backend.models.external_data_schema import ExternalDataSchema
    from products.warehouse_sources.backend.temporal.data_imports.pipelines.core.delta.table import DeltaTableRef
    from products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.load.batch_set import BatchSet
    from products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.messages import (
        ExportSignalMessage,
    )

BatchStep = Literal[
    "job_load",
    "idempotency_check",
    "deliver",
    "parquet_read",
    "table_open",
    "table_refresh",
    "partition",
    "cdc_enrich",
    "cdc_resolve",
    "schema_evolve",
    "ownership_check",
    "write",
    "mark_processed",
    "post_write",
    "compact_during_rebuild",
    "replace_rows",
]


class BatchStepTimer:
    """Wall-clock time of each step of one batch load, for the batch's log line and a histogram."""

    def __init__(self) -> None:
        self._seconds: dict[str, float] = {}

    @contextmanager
    def step(self, name: BatchStep) -> Iterator[None]:
        started = time.perf_counter()
        try:
            yield
        finally:
            elapsed = time.perf_counter() - started
            self._seconds[name] = self._seconds.get(name, 0.0) + elapsed
            BATCH_STEP_DURATION_SECONDS.labels(step=name).observe(elapsed)

    def seconds(self, name: BatchStep) -> float | None:
        return self._seconds.get(name)

    def log_fields(self) -> dict[str, int]:
        return {f"{name}_ms": round(seconds * 1000) for name, seconds in self._seconds.items()}


@frozen
class BatchContext:
    """What every step of one write reads: its batches, its job and schema, its table and its lease.

    It holds no Arrow rows. The orchestrator keeps the rows in one local variable, so a step that
    replaces them frees the rows it replaced.
    """

    batches: "BatchSet"
    job: "ExternalDataJob"
    schema: "ExternalDataSchema"
    table_ref: "DeltaTableRef"
    timer: BatchStepTimer
    attempt: int
    # Raises when the group lease was lost. The heartbeat finds a lost lease only between beats,
    # so each step with a lasting side effect checks again first.
    verify_ownership: Callable[[], None] | None

    @property
    def signal(self) -> "ExportSignalMessage":
        return self.batches.signal

    def check_ownership(self) -> None:
        if self.verify_ownership is not None:
            self.verify_ownership()

    @contextmanager
    def step(self, name: BatchStep, *, phase: str | None = None, lasting: bool = False) -> Iterator[None]:
        """Time one step. A `lasting` step checks the lease first, and a `phase` is reported to the watchdog."""
        if lasting:
            self.check_ownership()
        if phase is not None:
            report_phase(phase)
        with self.timer.step(name):
            yield
