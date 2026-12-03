"""One write's batches: a single batch, or a coalesced set of consecutive batches."""

import dataclasses

import pyarrow as pa

from posthog.dataclasses import frozen

from products.warehouse_sources.backend.temporal.data_imports.pipelines.core.delta.writer import commit_members_tag
from products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.coalescing import (
    CoalesceMember,
    runs_in_order,
)
from products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.messages import ExportSignalMessage
from products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.s3 import read_parquet
from products.warehouse_sources_queue.backend.core.batch_consumer import CoalescingDeclined


def combine_export_signals(signals: list[ExportSignalMessage]) -> ExportSignalMessage:
    """The message one write of several consecutive batches stands for.

    It starts where the first batch starts, so batch 0 keeps its overwrite and its partial-loading
    semantics, and it ends how the last batch ends, so a final batch in the set completes the run.
    When the set spans runs the message carries the first run's identity; each run's own completion
    comes from `final_run_signals`.
    """
    head, tail = signals[0], signals[-1]
    return dataclasses.replace(
        head,
        row_count=sum(signal.row_count for signal in signals),
        byte_size=sum(signal.byte_size for signal in signals),
        is_final_batch=tail.is_final_batch,
        total_batches=tail.total_batches,
        total_rows=tail.total_rows,
        data_folder=tail.data_folder or head.data_folder,
        schema_path=tail.schema_path or head.schema_path,
        cumulative_row_count=tail.cumulative_row_count,
    )


def final_run_signals(constituents: list[ExportSignalMessage]) -> list[ExportSignalMessage]:
    """One combined message per run whose last member of the set is its final batch, in load order.

    Each run completes on its own: its post-load, its job status and its cursor promotion happen
    in the order the runs were loaded, which is the order the loader would have completed them
    one batch at a time.
    """
    members = [CoalesceMember.from_signal(signal) for signal in constituents]
    finals: list[ExportSignalMessage] = []
    for run_uuid in runs_in_order(members):
        run_signals = [signal for signal in constituents if signal.run_uuid == run_uuid]
        if run_signals[-1].is_final_batch:
            finals.append(combine_export_signals(run_signals))
    return finals


def read_constituents(constituents: list[ExportSignalMessage]) -> pa.Table:
    """Read every constituent's parquet file and concatenate them in load order.

    Batches of one run were converged onto one accumulated schema when they were staged, so they
    normally concatenate as they are; a later batch, or a later run, can still carry a column an
    earlier one lacked, which permissive promotion fills with nulls. Anything that still does not
    fit declines the set, since nothing has been written yet.

    The order matters: the writer keeps the last row per key, so a later run's row for a key an
    earlier run also carried is the one that lands.
    """
    tables = [read_parquet(signal.s3_path) for signal in constituents]
    try:
        return pa.concat_tables(tables, promote_options="permissive")
    except (pa.ArrowInvalid, pa.ArrowTypeError, pa.ArrowNotImplementedError) as e:
        raise CoalescingDeclined(f"batch schemas do not concatenate: {e}") from e


@frozen
class BatchSet:
    """The batches that one write loads: one batch, or a coalesced set of consecutive batches.

    A single batch is a set of one, so each step handles both the same way. Only `coalesced` tells
    them apart, where a set must decline instead of skip, and where the Delta commit names each member.
    """

    # The message that the write stands for. For a set, it starts at the first batch and ends at the last.
    signal: ExportSignalMessage
    constituents: tuple[ExportSignalMessage, ...]
    coalesced: bool

    @classmethod
    def single(cls, signal: ExportSignalMessage) -> "BatchSet":
        return cls(signal=signal, constituents=(signal,), coalesced=False)

    @classmethod
    def coalesce(cls, signals: list[ExportSignalMessage]) -> "BatchSet":
        return cls(signal=combine_export_signals(signals), constituents=tuple(signals), coalesced=True)

    @property
    def members(self) -> list[tuple[str, int]]:
        """The (run, batch index) pairs that this write stands for."""
        return [(signal.run_uuid, signal.batch_index) for signal in self.constituents]

    @property
    def spans_one_run(self) -> bool:
        return all(signal.run_uuid == self.signal.run_uuid for signal in self.constituents)

    def read_rows(self) -> pa.Table:
        if self.coalesced:
            return read_constituents(list(self.constituents))
        return read_parquet(self.signal.s3_path)

    def final_runs(self) -> list[ExportSignalMessage]:
        """One message for each run that this write completes, in load order."""
        if self.coalesced:
            return final_run_signals(list(self.constituents))
        return [self.signal] if self.signal.is_final_batch else []

    def commit_metadata(self) -> dict[str, str]:
        """The tags of the Delta commit, so that a redelivery after a writer crash finds the commit.

        The tags find the commit even when the Redis dedup flag is missing. A set names every
        member, so the redelivery of each member finds the commit. See `is_batch_already_processed`.
        """
        metadata = {
            "run_uuid": self.signal.run_uuid,
            "batch_index": str(self.signal.batch_index),
        }
        if self.coalesced:
            metadata["batch_indexes"] = ",".join(
                str(index) for run_uuid, index in self.members if run_uuid == self.signal.run_uuid
            )
            if not self.spans_one_run:
                metadata["members"] = commit_members_tag(self.members)
        return metadata
