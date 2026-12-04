"""Celery tasks that core schedules or a view starts for warehouse_sources (see products/architecture.md, wiring couplings)."""

from products.warehouse_sources.backend.tasks import (
    apply_catalog_hints_to_synced_tables,
    sweep_stalled_schema_schedules,
    sweep_stopped_schema_syncs,
    validate_data_warehouse_table_columns,
)

__all__ = [
    "apply_catalog_hints_to_synced_tables",
    "sweep_stalled_schema_schedules",
    "sweep_stopped_schema_syncs",
    "validate_data_warehouse_table_columns",
]
