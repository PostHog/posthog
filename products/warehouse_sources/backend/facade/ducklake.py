from __future__ import annotations

from uuid import UUID

from posthog.hogql.database.database import get_data_warehouse_table_name

from products.warehouse_sources.backend.duckgres_naming import duckgres_data_imports_table_name_for_version
from products.warehouse_sources.backend.models.external_data_schema import ExternalDataSchema
from products.warehouse_sources.backend.models.table import DataWarehouseTable
from products.warehouse_sources.backend.temporal.data_imports.query_folder_state import (
    QueryFolderPointerHistory,
    query_folder_table_prefix,
)

from .contracts import DuckLakeImportedTable
from .types import ExternalDataSourceAccessMethod


def list_ducklake_imported_tables(team_id: int, naming_version: str) -> list[DuckLakeImportedTable]:
    tables = (
        DataWarehouseTable.objects.queryable()
        .filter(team_id=team_id, external_data_source__isnull=False)
        .exclude(external_data_source__access_method=ExternalDataSourceAccessMethod.DIRECT)
        .prefetch_related("externaldataschema_set__source")
    )

    imported_tables: list[DuckLakeImportedTable] = []
    for table in tables:
        external_schema = next(iter(table.externaldataschema_set.all()), None)
        if external_schema is None:
            continue

        imported_tables.append(
            DuckLakeImportedTable(
                logical_table_names=tuple(
                    dict.fromkeys((table.name, get_data_warehouse_table_name(external_schema.source, table.name)))
                ),
                physical_table_name=duckgres_data_imports_table_name_for_version(
                    external_schema.source.source_type,
                    external_schema.source.prefix,
                    external_schema.normalized_name,
                    naming_version,
                ),
            )
        )

    return imported_tables


def query_folder_publishing_job_id(*, team_id: int, schema_id: UUID, queryable_folder: str) -> str | None:
    """The import job that pointed the table at `queryable_folder`, or None when the pointer is
    elsewhere or the move was not recorded.

    A query folder with a fixed name is reused by later syncs, so the folder name alone does not
    identify a generation of the table; the job that published it does.
    """
    sync_type_config = (
        ExternalDataSchema.objects.filter(id=schema_id, team_id=team_id)
        .values_list("sync_type_config", flat=True)
        .first()
    )
    history = QueryFolderPointerHistory.from_config(sync_type_config, query_folder_table_prefix(queryable_folder))
    if history is None or history.active != queryable_folder:
        return None
    return history.active_job_id


def list_prepared_import_schemas(team_ids: list[int]) -> list[tuple[int, str, str]]:
    """Return `(team_id, schema_id, queryable_folder)` for active synced schemas with prepared Parquet folders."""
    if not team_ids:
        return []
    rows = (
        ExternalDataSchema.objects.filter(
            team_id__in=team_ids,
            deleted=False,
            should_sync=True,
            table__isnull=False,
        )
        .exclude(table__deleted=True)
        .exclude(table__queryable_folder__isnull=True)
        .exclude(table__queryable_folder="")
        .order_by("team_id", "id")
        .values_list("team_id", "id", "table__queryable_folder")
    )
    return [(int(team_id), str(schema_id), str(folder)) for team_id, schema_id, folder in rows]
