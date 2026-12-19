"""Partial data loading: publish each batch of a first sync for querying before the run completes."""

import deltalake as deltalake
import structlog

from posthog.exceptions_capture import capture_exception

from products.warehouse_sources.backend.models.external_data_job import ExternalDataJob
from products.warehouse_sources.backend.models.external_data_schema import ExternalDataSchema
from products.warehouse_sources.backend.models.table import DataWarehouseTable
from products.warehouse_sources.backend.temporal.data_imports.cdc.load_resolution import SCD2_APPEND_MODE
from products.warehouse_sources.backend.temporal.data_imports.pipelines.common.load import supports_partial_data_loading
from products.warehouse_sources.backend.temporal.data_imports.pipelines.core.hogql_schema import HogQLSchema
from products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_sync import (
    validate_schema_and_update_table,
)
from products.warehouse_sources.backend.temporal.data_imports.pipelines.pipeline_v3.messages import ExportSignalMessage
from products.warehouse_sources.backend.temporal.data_imports.util import prepare_s3_files_for_querying

logger = structlog.get_logger(__name__)


def partial_data_loading_applies(
    export_signal: ExportSignalMessage, schema: ExternalDataSchema, job: ExternalDataJob
) -> bool:
    """Whether this batch feeds partial data loading (first-ever sync of a new table, Stripe only).

    A reset or full refresh also loads the table from empty, but readers already query that
    table. It keeps its served copy until the final batch publishes the complete new one, so a
    reader never sees part of the rows. Only a table that this job created publishes each batch.

    Read before the write as well as after: `previous_file_uris` only exists to serve this
    feature, and collecting it means listing every file in the table. A history table never feeds
    it: partial loading publishes into the schema's own table, and incremental history batches go to
    a staging table first.
    """
    if (
        not export_signal.is_first_ever_sync
        or export_signal.cdc_write_mode == SCD2_APPEND_MODE
        or not supports_partial_data_loading(schema)
    ):
        return False
    served_table = schema.table
    return served_table is None or served_table.created_at >= job.created_at


async def handle_partial_data_loading(
    export_signal: ExportSignalMessage,
    job: ExternalDataJob,
    schema: ExternalDataSchema,
    delta_table: deltalake.DeltaTable,
    previous_file_uris: list[str],
    internal_schema: HogQLSchema,
) -> None:
    """Make data available for querying during first-ever sync for Stripe sources."""
    if not partial_data_loading_applies(export_signal, schema, job):
        return

    current_file_uris = delta_table.file_uris()

    if export_signal.batch_index == 0:
        new_file_uris = current_file_uris
    else:
        new_file_uris = list(set(current_file_uris) - set(previous_file_uris))
        modified_files = set(previous_file_uris) - set(current_file_uris)
        if modified_files:
            logger.warning(
                "Found modified files during first sync, skipping partial data loading",
                batch_index=export_signal.batch_index,
                modified_count=len(modified_files),
            )
            capture_exception(Exception(f"Found {len(modified_files)} modified delta files during first sync"))
            return

    if not new_file_uris:
        logger.debug("No new files to make queryable", batch_index=export_signal.batch_index)
        return

    logger.debug(
        "partial_data_loading",
        batch_index=export_signal.batch_index,
        new_file_count=len(new_file_uris),
        cumulative_row_count=export_signal.cumulative_row_count,
    )

    queryable_folder = await prepare_s3_files_for_querying(
        folder_path=job.folder_path(),
        table_name=export_signal.resource_name,
        file_uris=new_file_uris,
        delete_existing=(export_signal.batch_index == 0),
        use_timestamped_folders=False,
        logger=logger,
    )

    await validate_schema_and_update_table(
        run_id=str(job.id),
        team_id=job.team_id,
        schema_id=schema.id,
        table_schema_dict=internal_schema.to_hogql_types(),
        row_count=export_signal.cumulative_row_count,
        queryable_folder=queryable_folder,
        table_format=DataWarehouseTable.TableFormat.DeltaS3Wrapper,
        primary_keys=export_signal.primary_keys,
    )

    logger.debug(
        "partial_data_loading_complete",
        batch_index=export_signal.batch_index,
        queryable_folder=queryable_folder,
    )
