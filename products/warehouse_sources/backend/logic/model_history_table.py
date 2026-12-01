from django.db import transaction

from products.warehouse_sources.backend.models.table import DataWarehouseTable


def publish_model_history_table(team_id: int, name: str, url_pattern: str, queryable_folder: str) -> None:
    """Create or repoint the `<model>_history` table a data modeling snapshot publishes.

    Marked as a history table with `_ph_` naming, so its bookkeeping columns stay hidden and
    `_ph_is_current` resolves.
    """
    with transaction.atomic():
        table = (
            DataWarehouseTable.raw_objects.select_for_update().filter(team_id=team_id, name=name, deleted=False).first()
        )
        if table is None:
            table = DataWarehouseTable(
                team_id=team_id, name=name, created_via=DataWarehouseTable.CreatedVia.MATERIALIZED_VIEW
            )
        table.format = DataWarehouseTable.TableFormat.DeltaS3Wrapper
        table.url_pattern = url_pattern
        table.queryable_folder = queryable_folder
        table.mark_as_history_table(ph_naming=True)
        table.set_columns(table.get_columns())
        table.save(internally_computed_url_pattern=True)
