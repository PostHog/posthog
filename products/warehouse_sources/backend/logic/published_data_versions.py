from collections.abc import Collection
from uuid import UUID

from products.warehouse_sources.backend.models.external_data_schema import ExternalDataSchema
from products.warehouse_sources.backend.temporal.data_imports.query_folder_state import query_folder_publish_version


def published_data_versions(team_id: int, table_ids: Collection[UUID]) -> dict[UUID, str]:
    """For each synced table, a version that moves whenever a sync publishes the files that queries read.

    A reader that recorded a version before it read the table needs to read again only when the
    version has moved.
    A table is absent when no version can vouch for it: it has no sync schema or more than one, it
    never finished a sync, or its first load or a reset is in progress, which can publish partial
    data into the folder the table already points at.
    """
    if not table_ids:
        return {}
    rows = (
        ExternalDataSchema.objects.filter(team_id=team_id, table_id__in=list(table_ids))
        .exclude(deleted=True)
        .values_list(
            "table_id",
            "initial_sync_complete",
            "last_synced_at",
            "sync_type_config",
            "table__queryable_folder",
            "table__row_count",
            "table__size_in_s3_mib",
        )
    )
    versions: dict[UUID, str] = {}
    seen: set[UUID] = set()
    for table_id, initial_sync_complete, last_synced_at, sync_type_config, folder, row_count, size_in_s3_mib in rows:
        if table_id in seen:
            # Two schemas write this table, so no single sync describes it.
            versions.pop(table_id, None)
            continue
        seen.add(table_id)
        if initial_sync_complete and last_synced_at is not None:
            publish = query_folder_publish_version(folder, sync_type_config, last_synced_at)
            # The record of a publish is written best effort. A publish writes the row count and the
            # size together with the folder, so they move the version when the record was missed.
            versions[table_id] = f"{publish} {row_count} {size_in_s3_mib}"
    return versions
