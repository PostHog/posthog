"""The projections the loader writes besides the run's own table (the `identity` projection)."""

from __future__ import annotations

from collections.abc import Callable
from typing import Protocol

import pyarrow as pa

from products.warehouse_sources.backend.models.external_data_job import ExternalDataJob
from products.warehouse_sources.backend.models.external_data_schema import ExternalDataSchema
from products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.load.scd2_projection import (
    Scd2ProjectionWriter,
)
from products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.messages import (
    IDENTITY_PROJECTION,
    SCD2_PROJECTION,
    ExportSignalMessage,
    Projection,
)


class ProjectionWriter(Protocol):
    def stage(
        self,
        signal: ExportSignalMessage,
        batch: pa.Table,
        verify_ownership: Callable[[], None] | None,
        attempt: int,
    ) -> None:
        """Keep this batch's rows until the run's final batch. Skips a batch it kept already."""
        ...

    def publish(self, signal: ExportSignalMessage) -> None:
        """Write what the run's batches kept and publish it. Runs again safely."""
        ...


_WRITERS: dict[Projection, Callable[[ExternalDataSchema, ExternalDataJob], ProjectionWriter]] = {
    SCD2_PROJECTION: Scd2ProjectionWriter,
}

KNOWN_PROJECTIONS: tuple[Projection, ...] = (IDENTITY_PROJECTION, *_WRITERS)


def extra_projections(signal: ExportSignalMessage) -> list[Projection]:
    return [projection for projection in signal.projections if projection != IDENTITY_PROJECTION]


def projection_writers(
    signal: ExportSignalMessage, job: ExternalDataJob, schema: ExternalDataSchema
) -> list[ProjectionWriter]:
    return [_WRITERS[projection](schema, job) for projection in extra_projections(signal)]
