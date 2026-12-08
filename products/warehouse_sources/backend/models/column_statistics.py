import uuid
from collections.abc import Collection, Iterable, Mapping

from django.db import models

from posthog.models.scoping.root_mixin import TeamScopedRootMixin
from posthog.models.utils import CreatedMetaFields, UpdatedMetaFields, UUIDTModel, sane_repr

from products.warehouse_sources.backend.temporal.data_imports.naming_convention import (
    NamingConvention,
    fold_column_name,
)


class WarehouseColumnStatistics(TeamScopedRootMixin, CreatedMetaFields, UpdatedMetaFields, UUIDTModel):
    """Per-column data profile for a synced warehouse table, surfaced to the AI agent.

    One row per (table, column). Stats are derived from the Delta transaction log's per-file statistics
    (`num_records`, `null_count`, `min`, `max`) — aggregated across the snapshot's live files, so they
    reflect the whole current table without scanning any data and are correct for full-refresh, append and
    incremental-upsert syncs alike. Unlike [[WarehouseColumnAnnotation]] these are wholly system-owned and
    overwritten on every recompute (never user-edited), so there is no table-level row — `row_count` and
    `computed_at` are denormalised onto every column row.

    `min`/`max` are stored as strings because a column can be int, datetime, decimal, etc.; `column_type`
    records what they were computed against. delta-rs may omit log stats for some types (`has_min_max`
    is then False) and truncates long-string min/max, so treat string bounds as approximate.
    """

    # db_constraint=False on the FKs to hot tables (posthog_team, posthog_user): creating a real FK
    # constraint takes a SHARE ROW EXCLUSIVE lock on the parent, which stalls under write traffic. Team
    # scoping is enforced at the app level by TeamScopedRootMixin, and these are derived rows, so we don't
    # need DB-level referential integrity here. The table FK targets a non-hot table, so it keeps its constraint.
    team = models.ForeignKey("posthog.Team", on_delete=models.CASCADE, db_constraint=False, related_name="+")
    created_by = models.ForeignKey(
        "posthog.User", on_delete=models.SET_NULL, null=True, blank=True, db_constraint=False, related_name="+"
    )
    table = models.ForeignKey(
        "warehouse_sources.DataWarehouseTable", on_delete=models.CASCADE, related_name="column_statistics"
    )
    column_name = models.CharField(max_length=400)
    column_type = models.CharField(max_length=400, blank=True, default="")

    # Denormalised onto every column row — one recompute writes them all atomically.
    row_count = models.BigIntegerField(null=True)
    null_count = models.BigIntegerField(null=True)
    null_fraction = models.FloatField(null=True)
    min_value = models.TextField(null=True, blank=True)
    max_value = models.TextField(null=True, blank=True)
    # False when the Delta log carried no min/max for this column (e.g. nested/binary types).
    has_min_max = models.BooleanField(default=False)

    computed_at = models.DateTimeField(null=True)
    # Delta table version the stats were computed against; provenance + lets us spot staleness.
    computed_for_delta_version = models.BigIntegerField(null=True)
    # How the stats were produced. "delta_log" (a full Add-action scan) or "incremental" (folded commits
    # on top of a prior scan); reserved values for a future scan/sample basis too.
    stats_basis = models.CharField(max_length=32, default="delta_log")
    # When the last full Add-action scan wrote this row. Unlike `computed_at`, an incremental fold
    # leaves this alone, so it anchors how long the folded numbers have gone uncorrected by a full
    # scan. Null on rows written before this field existed; treat null the same as `computed_at`
    # (every row was a full scan before incremental folding existed).
    full_scan_at = models.DateTimeField(null=True)
    # When a run last confirmed these stats are current: every recompute, and a run that found the Delta
    # version unchanged. That skip writes no stats, so `computed_at` does not move; the post-import gate
    # reads this so a quiet table is checked once per recompute interval, not on every sync.
    checked_at = models.DateTimeField(null=True)

    __repr__ = sane_repr("table_id", "column_name", "computed_at")

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["table", "column_name"], name="unique_table_column_statistics"),
        ]


COLUMN_STATISTICS_NAME_MAX_LENGTH = 400


def folded_stat_column_names(names: Iterable[str]) -> set[str]:
    result: set[str] = set()
    for name in names:
        if isinstance(name, str):
            result.add(fold_column_name(name))
            normalized = NamingConvention.normalize_identifier(name, max_length=COLUMN_STATISTICS_NAME_MAX_LENGTH)
            result.add(fold_column_name(normalized))
    return result


def clear_masked_column_bounds(
    team_id: int,
    table_id: uuid.UUID | None,
    masked_columns: list[str] | None,
    *,
    column_source_names: Mapping[str, str] | None = None,
    known_source_columns: Iterable[str] | None = None,
) -> None:
    """Drop the stored min and max of masked columns. They hold plaintext from before the mask."""
    if not masked_columns or table_id is None:
        return
    from products.warehouse_sources.backend.temporal.data_imports.sources.common.sql.projection import (
        expand_masked_storage_names,
        is_storage_column_masked,
    )

    mapped_exact, unmapped_folded = expand_masked_storage_names(
        masked_columns, column_source_names, known_source_columns
    )
    if not (mapped_exact or unmapped_folded):
        return
    statistics = WarehouseColumnStatistics.objects.for_team(team_id).filter(table_id=table_id, has_min_max=True)
    stale = [
        stat_id
        for stat_id, name in statistics.values_list("id", "column_name")
        if is_storage_column_masked(name, mapped_exact, unmapped_folded)
    ]
    if stale:
        statistics.filter(id__in=stale).update(min_value=None, max_value=None, has_min_max=False)


def delete_stale_column_statistics(team_id: int, table_id: uuid.UUID | None, retained_columns: Iterable[str]) -> None:
    """Delete stored column statistics for columns no longer selected or present on the table."""
    if table_id is None:
        return
    retained = folded_stat_column_names(retained_columns)
    statistics = WarehouseColumnStatistics.objects.for_team(team_id).filter(table_id=table_id)
    stale = [
        stat_id
        for stat_id, name in statistics.values_list("id", "column_name")
        if fold_column_name(name) not in retained
    ]
    if stale:
        statistics.filter(id__in=stale).delete()


def masked_stat_columns_by_table(team_id: int, table_ids: Collection[uuid.UUID]) -> dict[uuid.UUID, set[str]]:
    """Folded stat column names currently masked (or pending mask) per table ID."""
    if not table_ids:
        return {}
    from products.warehouse_sources.backend.models.external_data_schema import ExternalDataSchema
    from products.warehouse_sources.backend.models.table import DataWarehouseTable

    tables = list(DataWarehouseTable.objects.filter(team_id=team_id, id__in=table_ids))
    if not tables:
        return {}
    schemas_by_table_id: dict[uuid.UUID, list[ExternalDataSchema]] = {}
    for schema in (
        ExternalDataSchema.objects.filter(team_id=team_id, table_id__in=[table.id for table in tables])
        .exclude(deleted=True)
        .only("id", "table_id", "enabled_columns", "masked_columns", "sync_type_config", "deleted")
    ):
        if schema.table_id is not None:
            schemas_by_table_id.setdefault(schema.table_id, []).append(schema)
    unlinked_history = [table for table in tables if table.id not in schemas_by_table_id and table.is_history_table]
    unlinked_retained = [
        table for table in tables if table.id not in schemas_by_table_id and not table.is_history_table
    ]
    if unlinked_history:
        for table_id, owners in DataWarehouseTable.owning_schemas_by_history_table_id(unlinked_history).items():
            schemas_by_table_id[table_id] = owners
    if unlinked_retained:
        for table_id, owners in DataWarehouseTable.owning_schemas_by_retained_table_id(unlinked_retained).items():
            schemas_by_table_id[table_id] = owners

    result: dict[uuid.UUID, set[str]] = {}
    unmapped_states = {}
    for table in tables:
        table.__dict__["_active_external_data_schemas"] = schemas_by_table_id.get(table.id, [])
        mask_state = table._table_mask_state()
        masked = mask_state.masked | mask_state.pending_masked
        if masked:
            result[table.id] = folded_stat_column_names(masked)
        if mask_state.masked_unmapped or mask_state.pending_masked_unmapped:
            unmapped_states[table.id] = mask_state
    if unmapped_states:
        for stat_table_id, stat_col_name in (
            WarehouseColumnStatistics.objects.for_team(team_id)
            .filter(table_id__in=unmapped_states)
            .values_list("table_id", "column_name")
        ):
            if unmapped_states[stat_table_id].is_masked_or_pending(stat_col_name):
                result.setdefault(stat_table_id, set()).add(fold_column_name(stat_col_name))
    return result
